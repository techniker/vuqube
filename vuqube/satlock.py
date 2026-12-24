"""Lock onto a TV satellite: a small scan around it, point at its peak, watch the level.

The receiver does not answer, so a lock is not a decoded signal: it means that the dish
points at an RF peak where the satellite is expected.
"""
import asyncio
import contextlib
import logging
import math
import time

from .errors import Busy, ControllerError, Faulted, LeaseEnded, OutOfLimits, Stopped
from .feeds import Signal
from .lnb import setup_for, tune_arguments
from .orientation import MOVED
from .protocol import ProtocolError
from .satscan import (_read_points, _separation, find_peaks, load_satellites, look_angles,
                      match)
from .scan import NotPossible, ScanSpec
from .transport import LinkDown, TransportError

log = logging.getLogger(__name__)

_AZ_MARGIN, _EL_MARGIN = 5, 3  # deg to each side of the expected position
_BUSY = ("scanning", "pointing")
_WATCHING = ("locked", "signal_lost")
_CLEAR = 0.35        # share of the peak's height that counts as signal
_LOW_READINGS = 5    # in a row that mean the signal is lost
_GOOD_READINGS = 2   # in a row that mean it is back
_FIRST_READINGS = 8  # to find a signal after pointing
_MOVED = 1.5         # deg from where it was locked
_WIDEST = 6          # deg from the expected position, however inaccurate the orientation is


def quiet_level(levels):
    """Mean and standard deviation of the noise, from the lowest quarter only.

    In a small region along the arc most points can hold signal, so that their median
    says nothing about the background.
    """
    ordered = sorted(levels)
    low, high = (ordered[int(share * (len(ordered) - 1))] for share in (0.05, 0.25))
    sigma = max(1.0, (high - low) / 0.97)  # as these quantiles lie in a normal distribution
    return high + 0.674 * sigma, sigma


def choose_peak(points, az, el, min_snr, reach):
    """(background, the peak nearest to the expected position or None).

    Only peaks within `reach` deg count, however strong others are.
    """
    if not points:
        return None, None
    background, sigma = quiet_level([rf for _, _, rf in points])
    # find_peaks takes the background from the majority of the points: provide one.
    where = points[0][:2]
    quiet = [(*where, background + step * 0.6745 * sigma) for step in (-1, 0, 1)]
    peaks = [(_separation(peak.az, peak.el, az, el), peak)
             for peak in find_peaks(points + quiet * (2 * len(points)), min_snr)]
    near = [entry for entry in peaks if entry[0] <= reach]
    return background, min(near)[1] if near else None


class SatLock:
    """One lock at a time. All methods belong to the controller's event loop.

    Close it before the scan engine. It never moves the dish without a new request.
    """

    def __init__(self, controller, scans, satscan, data_dir):
        self._controller = controller
        self._scans = scans
        self._satscan = satscan
        self._orientation = satscan.orientation
        self._data_dir = data_dir
        self._guard = asyncio.Lock()  # one request at a time
        self._task = None
        self._closed = False
        self._version = 0
        self._changed = Signal()
        self._reset("idle", "")

    async def start(self):
        """Nothing is resumed after a restart."""

    async def close(self):
        """End the watching. A running scan is left to the scan engine."""
        async with self._guard:
            await self._end_task()
            self._closed = True
            self._changed.fire()

    # State

    def _reset(self, state, message, satellite=None):
        self._state = {"state": state, "satellite": satellite, "scan_id": None, "peak": None,
                       "rf": None, "background": None, "others": [], "setup": None,
                       "message": message}

    def _update(self, **changes):
        self._state.update(changes)
        self._version += 1
        self._changed.fire()

    def state(self):
        """The LockState, ready for JSON."""
        return dict(self._state)

    async def subscribe(self):
        """The current state, then the latest one after every change."""
        seen = None
        while not self._closed:
            if seen == self._version:
                await self._changed.wait()
                continue
            seen = self._version
            yield self.state()

    def satellites(self):
        """What can be chosen, and what is missing before a lock is possible."""
        plan = self._satscan.plan()
        rough = plan["problem"] and self._orientation.run_needed()
        if rough and not self._orientation.site_problem():
            # Good enough to choose one; a lock begins with an orientation run.
            plan = self._satscan.plan(self._orientation.best()[0]) | {"problem": None}
        lnb_type = self._controller._config.get("lnb.type")
        satellites = []
        for entry in plan["satellites"]:
            entry = dict(entry)
            transponder = entry.pop("transponder", None)
            if rough and entry["dish_az"] is not None:
                entry["within_reach"] = self._can_rise(entry["dish_el"])
            satellites.append(entry | {
                "setup": setup_for(entry["name"], transponder, lnb_type)})
        return {"problem": plan["problem"], "list_problem": plan["satellites_problem"],
                "satellites": satellites}

    # Requests

    async def lock(self, longitude, volts=None, tone=None):
        """Start to lock onto the listed satellite at `longitude`. Returns once its scan
        has begun; raises if the request is refused.

        The LNB and the receiver are set for the satellite; given `volts` or `tone` win."""
        async with self._guard:
            if self._closed:
                raise Busy("the service is stopping")
            if self._state["state"] in _BUSY:
                raise Busy(f"already locking onto {self._state['satellite']['name']}")
            run_first = self._orientation.run_needed()
            target = self._expected(longitude) if run_first else self._target(longitude)
            setup = self._setup(target, volts, tone)
            self._need_rest()
            if run_first:
                self._orientation.check_ready()
            await self._end_task()
            self._orientation.drop_offer()  # it was for the last one
            self._reset("scanning", f"setting the LNB for {target['name']}",
                        {"name": target["name"], "longitude": target["longitude"]})
            self._update()
            moves, lease, scan_id = self._orientation.moves, None, None
            try:
                epoch = self._controller._gate.epoch
                if run_first:
                    lease = self._orientation.begin()
                    self._update(message="an orientation run comes first")
                else:
                    scan_id = await self._begin(target, setup, epoch)
            except BaseException as error:
                self._update(state="failed", message=str(error) or "the scan did not start")
                raise
            self._task = asyncio.create_task(
                self._run(target, setup, scan_id, epoch, moves, lease))
            if lease:  # also if the task is ended before it begins
                self._task.add_done_callback(lambda _: lease.release())

    async def _begin(self, target, setup, epoch):
        """Set the LNB and begin the scan; returns its id."""
        spec = self._spec(target)
        await self._configure(setup)
        self._not_stopped_since(epoch)
        self._update(setup=setup)
        scan_id = await self._scans.begin(spec)
        self._update(scan_id=scan_id, message=f"scanning around {target['name']}"
                     + ("" if setup["tuned"] else
                        f"; the receiver is not tuned: {setup['note']}"))
        return scan_id

    async def cancel(self):
        """End the lock. A move under way still runs to its end."""
        async with self._guard:
            await self._end_task()
            scan_id, progress = self._state["scan_id"], self._scans.progress()
            if self._state["state"] == "scanning" and progress \
                    and (progress["id"], progress["state"]) == (scan_id, "running"):
                with contextlib.suppress(NotPossible):  # it has just ended
                    await self._scans.cancel()
            active = self._state["state"] in _BUSY + _WATCHING
            self._reset("idle", "cancelled by the operator" if active else "")
            self._update()

    async def _end_task(self):
        task, self._task = self._task, None
        if task:
            task.cancel()
            await asyncio.wait({task})

    def _listed(self, longitude):
        listed, _ = load_satellites(self._data_dir)
        listed = [s for s in listed if abs(s["longitude"] - longitude) < 0.01]
        if not listed:
            raise ValueError(f"there is no satellite at longitude {longitude:g} in the list")
        return listed[0]

    def _can_rise(self, el):
        """Whether an elevation that is only known roughly may be within the limits."""
        get = self._controller._config.get
        return get("limits.el_min") - 5 <= el <= get("limits.el_max") + 5

    def _expected(self, longitude):
        """The chosen satellite before an orientation run; raises if that is in vain."""
        site = self._orientation.site()
        if site is None:
            raise ValueError(self._orientation.site_problem())
        chosen = self._listed(longitude)
        _, el = look_angles(site.lat, site.lon, chosen["longitude"])
        if el <= 0:
            raise OutOfLimits(f"{chosen['name']} is below the horizon at this site")
        if not self._can_rise(el):
            raise OutOfLimits(f"{chosen['name']} is out of reach: it stands {el:.1f} deg high")
        return chosen

    def _target(self, longitude):
        """The chosen satellite with its dish angles; raises if it cannot be reached."""
        plan = self._satscan.plan()
        if not plan["aligned"]:
            raise ValueError(plan["problem"])
        chosen = self._listed(longitude)
        name = chosen["name"]
        for entry in plan["satellites"]:
            if entry["longitude"] == chosen["longitude"]:
                break
        else:
            raise OutOfLimits(f"{name} is below the horizon at this site")
        if not entry["within_reach"]:
            get = self._controller._config.get
            raise OutOfLimits(
                f"{name} is out of reach: it is at azimuth {entry['dish_az']:.1f}, elevation "
                f"{entry['dish_el']:.1f} deg of the dish (compass {entry['compass_az']:.1f}), "
                f"and the limits are {get('limits.az_min'):g} to {get('limits.az_max'):g} and "
                f"{get('limits.el_min'):g} to {get('limits.el_max'):g} deg")
        return entry | {"pose": self._orientation.pointing()}

    def _setup(self, target, volts, tone):
        """The LNB and receiver settings for the target."""
        if volts is not None and (type(volts) is not int or volts not in (13, 18)):
            raise ValueError("volts must be 13 or 18")
        if tone is not None and type(tone) is not bool:
            raise ValueError("tone must be true or false")
        return setup_for(target["name"], target.get("transponder"),
                         self._controller._config.get("lnb.type"), volts, tone)

    async def _configure(self, setup):
        """Set the LNB, and the receiver if possible; raises unless the LNB reports it."""
        wanted = setup["volts"], setup["tone"]
        if setup["tuned"]:
            await self._controller.tune(*tune_arguments(setup))
        else:
            await self._controller.set_lnb(*wanted)
        volts, tone = await self._controller.read_lnb()
        if (volts, tone) != wanted:
            raise NotPossible(
                f"the LNB reports {volts} V, tone {'on' if tone else 'off'} instead of "
                f"{wanted[0]} V, tone {'on' if wanted[1] else 'off'}; the dish was not moved")

    def _need_rest(self):
        """Refuse before the LNB is touched, if the scan could not begin anyway."""
        self._controller.clear_passing_fault()
        state = self._controller.snapshot()
        if state["state"] == "offline":
            raise LinkDown("the dish is not connected")
        if state["fault"]:
            raise Faulted(f"motion is blocked: {state['fault']['message']}")
        if state["state"] != "idle":
            raise Busy("the dish is in use")

    def _spec(self, target):
        """The region around the satellite, in whole degrees within the limits."""
        get = self._controller._config.get
        region, reach = {}, self._reach()
        flat = math.cos(math.radians(target["dish_el"]))
        for axis, margin in (("az", max(_AZ_MARGIN, reach / flat + 1)),
                             ("el", max(_EL_MARGIN, reach))):
            place = target[f"dish_{axis}"]
            region[f"{axis}_min"] = max(math.floor(place - margin),
                                        math.ceil(get(f"limits.{axis}_min")))
            region[f"{axis}_max"] = min(math.ceil(place + margin),
                                        math.floor(get(f"limits.{axis}_max")))
        return ScanSpec(**region)

    def _reach(self):
        """deg from the expected position within which a peak counts."""
        return max(self._controller._config.get("satscan.beam_deg"),
                   min(self._orientation.accuracy(), _WIDEST))

    def _not_stopped_since(self, epoch):
        """While no lease is held, a STOP shows only here."""
        if self._controller._gate.epoch != epoch:
            raise Stopped("stopped")

    # The lock itself

    async def _run(self, target, setup, scan_id, epoch, moves, lease):
        try:
            if lease:
                site = self._orientation.site()
                _, el = look_angles(site.lat, site.lon, target["longitude"])
                await self._orientation.perform(
                    lease, el, lambda text: self._update(message=text))
                self._not_stopped_since(epoch)
                target = self._target(target["longitude"])
                self._need_rest()
                scan_id = await self._begin(target, setup, epoch)
            await self._lock(target, setup, scan_id, epoch, moves)
        except (ControllerError, TransportError, ProtocolError, OSError) as error:
            self._fail(f"{target['name']}: {error or type(error).__name__}")
        except Exception as error:
            log.exception("the lock failed")
            self._fail(f"internal error: {type(error).__name__}")

    def _fail(self, message):
        self._update(state="failed", message=message)
        self._controller.events.add("warning", f"satellite lock failed: {message}")

    def _end(self, message):
        self._reset("idle", message)
        self._update()
        self._controller.events.add("info", message)

    async def _lock(self, target, setup, scan_id, epoch, moves):
        name = target["name"]
        meta = await self._scan_ended(scan_id)
        if meta["state"] != "done":
            return self._fail(f"the scan for {name} did not finish: {meta['message']}")
        self._update(message="evaluating the scan")
        get = self._controller._config.get
        reach = self._reach()
        background, peak = await asyncio.to_thread(
            lambda: choose_peak(_read_points(self._scans.points_path(scan_id)),
                                target["dish_az"], target["dish_el"],
                                get("satscan.min_snr"), reach))
        if background is not None:
            self._update(background=round(background, 1))
        if not peak:
            return self._fail(f"no signal found within {reach:g} deg of the expected position "
                              f"of {name}; the dish was not pointed at it")
        if await self._controller.read_lnb() != (setup["volts"], setup["tone"]):
            return self._end(f"the lock on {name} has ended: the LNB was changed")
        self._update(state="pointing", message=f"pointing at {name}", others=self._others(
            peak, target), peak={"az": round(peak.az, 2), "el": round(peak.el, 2),
                                 "level": round(peak.level), "snr": round(peak.snr, 1)})
        self._not_stopped_since(epoch)
        if self._orientation.moves != moves:
            return self._fail(f"{name}: {MOVED}")
        await self._point(peak)
        # A weak peak must still stand out from the noise.
        clear = background + max(_CLEAR * peak.level, 3 * peak.level / peak.snr)
        await self._watch(name, clear, setup, moves, lambda: self._orientation.note_lock(
            name, target["pose"], (target["dish_az"], target["dish_el"]), (peak.az, peak.el)))

    async def _scan_ended(self, scan_id):
        async with contextlib.aclosing(self._scans.subscribe()) as updates:
            async for _ in updates:
                if self._scans.meta(scan_id)["state"] != "running":
                    break
        return self._scans.meta(scan_id)

    def _others(self, peak, target):
        """Satellites that the beam covers as well, or that the accuracy of the orientation
        cannot rule out, so that they could be the source."""
        alignment = self._satscan._alignment(self._satscan._site())
        if not alignment:
            return []
        listed, _ = load_satellites(self._data_dir)
        return [c.name for c in match(peak, alignment, listed, self._reach())
                if c.longitude != target["longitude"]]

    async def _point(self, peak):
        get = self._controller._config.get
        place = {axis: min(max(getattr(peak, axis), get(f"limits.{axis}_min")),
                           get(f"limits.{axis}_max")) for axis in ("az", "el")}
        with self._controller.acquire("satellite lock") as lease:
            try:
                await lease.goto(**place)
                await lease.wait_idle()
            except ControllerError as error:
                try:
                    lease.check()
                except LeaseEnded as ended:  # knows the reason better
                    raise ended from error
                raise

    async def _watch(self, name, clear, setup, moves, on_lock):
        """Follow the level that the controller reads at rest, without holding the dish."""
        since, streak, readings, home, targets = time.time(), 0, 0, None, None
        async for now in self._controller.subscribe():
            if now["state"] == "offline":
                return self._fail(f"{name}: the connection to the dish was lost")
            if now["fault"]:
                return self._fail(f"{name}: {now['fault']['message']}")
            if self._orientation.moves != moves:
                return self._end(f"the lock on {name} has ended: {MOVED}")
            place = {axis: now[axis]["value"] for axis in ("az", "el")}
            if targets is None:
                targets = now["targets"]
            if now["owner"] or any(now["moving"].values()) or now["targets"] != targets \
                    or home and any(abs(place[a] - home[a]) > _MOVED for a in home):
                return self._end(f"the lock on {name} has ended: the dish was moved")
            volts, tone = now["lnb_volts"], now["lnb_tone"]
            if volts["available"] and tone["available"] \
                    and (volts["value"], tone["value"]) != (setup["volts"], setup["tone"]):
                return self._end(f"the lock on {name} has ended: the LNB was changed")
            rf = now["rf"]
            if not rf["available"] or rf["ts"] <= since:
                continue
            since = rf["ts"]
            readings += 1
            changes, good = {"rf": rf["value"]}, rf["value"] >= clear
            state = self._state["state"]
            streak = streak + 1 if good != (state == "locked") else 0
            if good and (state == "pointing" or streak >= _GOOD_READINGS):
                if state == "pointing":
                    on_lock()
                home = home or place
                changes |= {"state": "locked", "message": f"locked onto {name}"}
            elif state == "locked" and streak >= _LOW_READINGS:
                changes |= {"state": "signal_lost", "message":
                            f"the signal of {name} is lost; the dish still points there"}
            elif state == "pointing" and readings >= _FIRST_READINGS:
                self._update(**changes)
                return self._fail(f"the dish points at the peak of {name}, but the level "
                                  "there does not stand out from the background")
            if changes.get("state", state) != state:
                streak = 0
                self._controller.events.add(
                    "info" if good else "warning", changes["message"])
            self._update(**changes)
