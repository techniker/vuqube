"""Sky scans: RF level over a region, row by row from low to high elevation.

Each scan has a directory scans/<id>/ in the data directory with meta.json and
points.csv. A row is only ever measured from its low to its high azimuth.
"""
import asyncio
import contextlib
import csv
import dataclasses
import json
import logging
import math
import os
import re
import secrets
import shutil
import statistics
import time
from collections import deque
from pathlib import Path

from .errors import Busy, ControllerError, LeaseEnded, OutOfLimits, Stopped
from .protocol import ProtocolError
from .transport import LinkDown, TransportError

log = logging.getLogger(__name__)

HEADER = "row,ts,az,el,rf\n"

_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")
_ACTIVE = ("running", "paused")
_BATCH_PERIOD = 0.5   # s between batches of points for a live display
# deg that a sweep goes beyond the region, as far as the limits allow: the dish stops up to
# 1 deg short, at another place in every row.
_BEYOND = 1
_GLITCHES = 5         # unusable readings in a row that end a sweep
_ATTEMPTS = 3         # per row
# s of silence after an elevation move. Traffic makes the dish stop too low, and it only
# creeps to its target in silence. A sweep that begins earlier can push it off again.
_QUIET = 1.5
_QUEUE_SIZE = 500     # updates kept for a slow subscriber

# For estimate(), from docs/dish/limits.md
_AZ_SPEED = 25.0      # deg/s
_AZ_SETTLE = 2.0      # s after a long move
_EL_STEP = 2.0        # s, during which azimuth returns as well
_EL_READ = 0.7        # s
_STEP_SETTLE = 1.3    # s after a short azimuth step
_RF_READ = 0.02       # s


class UnknownScan(ControllerError):
    code = "unknown_scan"


class NotPossible(ControllerError):
    """The state of the scan does not allow this."""
    code = "scan_state"


class StorageError(ControllerError):
    code = "storage"


@dataclasses.dataclass(frozen=True)
class ScanSpec:
    """The region in whole dish degrees. az_step, settle_s and samples are used by the
    precise mode only. Raises ValueError if the values make no sense."""
    az_min: int
    az_max: int
    el_min: int
    el_max: int
    mode: str = "fast"
    el_step: int = 1
    az_step: int = 1
    settle_s: float = 0.5
    samples: int = 3

    def __post_init__(self):
        if self.mode not in ("fast", "precise"):
            raise ValueError("mode must be fast or precise")
        whole = ["az_min", "az_max", "el_min", "el_max", "el_step"]
        if self.mode == "fast":
            for name in ("az_step", "settle_s", "samples"):
                object.__setattr__(self, name, getattr(type(self), name))
        else:
            whole += ["az_step", "samples"]
            if not _is_number(self.settle_s) or not 0 <= self.settle_s <= 60:
                raise ValueError("settle_s must be a number from 0 to 60")
        for name in whole:
            value = getattr(self, name)
            if not _is_number(value) or value != int(value):
                raise ValueError(f"{name} must be a whole number")
            object.__setattr__(self, name, int(value))
        if self.az_min >= self.az_max:
            raise ValueError("az_min must be less than az_max")
        if self.el_min > self.el_max:
            raise ValueError("el_min must not be greater than el_max")
        if self.el_step < 1:
            raise ValueError("el_step must be at least 1")
        if self.mode == "precise":
            if self.az_step < 1:
                raise ValueError("az_step must be at least 1")
            if not 1 <= self.samples <= 1000:
                raise ValueError("samples must be from 1 to 1000")

    @classmethod
    def from_dict(cls, data, config):
        """What is missing comes from the configuration: by default the full reachable
        sky. The result is within the limits."""
        if not isinstance(data, dict):
            raise ValueError("a scan needs an object with its parameters")
        names = {field.name for field in dataclasses.fields(cls)}
        if unknown := set(data) - names:
            raise ValueError(f"unknown parameters: {', '.join(sorted(map(str, unknown)))}")
        defaults = {name: config.get(f"scan.{name}")
                    for name in ("mode", "el_step", "az_step", "settle_s", "samples")}
        for axis in ("az", "el"):
            defaults[f"{axis}_min"] = math.ceil(config.get(f"limits.{axis}_min"))
            defaults[f"{axis}_max"] = math.floor(config.get(f"limits.{axis}_max"))
        spec = cls(**defaults | data)
        spec.validate(config)
        return spec

    def validate(self, config):
        """Raise OutOfLimits if the region is not within the configured limits."""
        for axis, label in (("az", "azimuth"), ("el", "elevation")):
            low, high = config.get(f"limits.{axis}_min"), config.get(f"limits.{axis}_max")
            if getattr(self, f"{axis}_min") < low or getattr(self, f"{axis}_max") > high:
                raise OutOfLimits(f"the {label} range must be within {low:g} to {high:g} deg")

    @property
    def rows(self):
        """The elevations."""
        return range(self.el_min, self.el_max + 1, self.el_step)

    @property
    def stops(self):
        """The azimuths of the precise mode."""
        return range(self.az_min, self.az_max + 1, self.az_step)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def estimate(spec):
    """Seconds a scan takes, without the way to its first point."""
    return len(spec.rows) * _row_time(spec)


def _row_time(spec):
    sweep = (spec.az_max - spec.az_min + 2 * _BEYOND) / _AZ_SPEED + _AZ_SETTLE
    if spec.mode == "precise":
        point = spec.settle_s + spec.samples * _RF_READ
        steps = len(spec.stops)
        sweep = steps * point + (steps - 1) * (spec.az_step / _AZ_SPEED + _STEP_SETTLE)
        back = (spec.stops[-1] - spec.az_min) / _AZ_SPEED + _AZ_SETTLE
    else:
        back = sweep
    return max(back, _EL_STEP) + _QUIET + _EL_READ + sweep


def load_points(path):
    """The points as [row, ts, az, el, rf]. Damaged lines and a cut-off last one are
    left out."""
    points = []
    with open(path, newline="") as file:
        lines = [line for line in file if line.endswith("\n")]
    for fields in csv.reader(lines[1:]):
        with contextlib.suppress(ValueError):
            row, *values = fields
            if len(values) == 4:
                points.append([int(row), *map(float, values)])
    return points


class ScanEngine:
    """Runs one scan at a time. All methods belong to the controller's event loop.

    Close it before the controller. States of a scan: running, paused, done, cancelled.
    """

    def __init__(self, controller, data_dir):
        self._controller = controller
        self._clock = controller._transport
        self._root = Path(data_dir) / "scans"
        self._scans = {}
        self._task = None
        self._ending = None       # (state, message) that pause, cancel or close asked for
        self._finishing = False
        self._current = None      # id of the running scan, or of the last one
        self._message = ""
        self._fraction = 0.0      # of the current row
        self._row_points = []     # of the current row
        self._unsaved = 0         # how many of them are not in the file yet
        self._pace = None         # (time, rows done) when this run began
        self._queues = set()
        self._closed = False

    # Life cycle

    async def start(self):
        """Load the scans. Interrupted ones become paused; the dish is not moved."""
        self._scans = await _in_thread(self._load)
        paused = [id for id, meta in self._scans.items() if meta["state"] == "paused"]
        if paused:
            self._current = max(paused)
            self._message = self._scans[self._current]["message"]

    async def close(self):
        """Pause a running scan, to be resumed after the next start."""
        await self._end("paused", "the service was stopped")
        self._closed = True
        for queue in self._queues:
            queue.close()

    def _load(self):
        self._root.mkdir(parents=True, exist_ok=True)
        scans = {}
        for path in sorted(self._root.iterdir()):
            if not _ID.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
                continue
            try:
                meta = json.loads((path / "meta.json").read_text())
                ScanSpec(**meta["spec"])
                missing = {"state", "message", "created", "rows", "rows_done", "points",
                           "bytes"} - set(meta)
            except (OSError, ValueError, KeyError, TypeError) as error:
                log.warning("scan %s cannot be used: %s", path.name, error)
                continue
            if missing:
                log.warning("scan %s cannot be used: no %s", path.name, sorted(missing))
                continue
            meta["id"] = path.name
            if meta["state"] == "running":
                meta.update(state="paused", message="interrupted by a restart")
                try:
                    _cut_off_partial_line(path / "points.csv")
                    self._write_meta(meta)
                except OSError as error:
                    log.warning("scan %s could not be updated: %s", path.name, error)
            scans[path.name] = meta
        return scans

    # Control

    async def begin(self, spec):
        """Start a scan and return its id."""
        await self._saved()
        spec.validate(self._controller._config)
        lease = self._acquire()
        try:
            now = time.time()
            id = time.strftime("%Y%m%d-%H%M%S-", time.gmtime(now)) + secrets.token_hex(2)
            state, pose = self._controller.snapshot(), self._controller.pose()
            meta = {"id": id, "created": now, "state": "running", "message": "",
                    "spec": dataclasses.asdict(spec), "rows": len(spec.rows), "rows_done": 0,
                    "points": 0, "bytes": len(HEADER), "estimate_s": round(estimate(spec)),
                    "finished": None,
                    "lnb_volts": state["lnb_volts"]["value"],
                    "lnb_tone": state["lnb_tone"]["value"],
                    "heading_offset": pose and pose.heading_offset}
            with _storing("the scan could not be created"):
                await _in_thread(self._create, meta)
            self._scans[id] = meta
            self._launch(meta, spec, lease)
        except BaseException:
            lease.release()
            raise
        return id

    async def resume(self, id):
        """Continue a paused scan with its first unfinished row."""
        await self._saved()
        meta = self._get(id)
        if meta["state"] != "paused":
            raise NotPossible(f"the scan is {meta['state']}, not paused")
        spec = ScanSpec(**meta["spec"])
        spec.validate(self._controller._config)
        lease = self._acquire()
        try:
            with _storing("the scan could not be resumed"):
                await _in_thread(_truncate, self._path(id) / "points.csv", meta["bytes"])
                running = meta | {"state": "running", "message": ""}
                await _in_thread(self._write_meta, running)
            meta.update(running)
            self._launch(meta, spec, lease)
        except BaseException:
            lease.release()
            raise

    async def _saved(self):
        """A scan that has ended may still be saving its data, for a moment. A stop
        meanwhile is meant for the scan that waits here, too."""
        epoch = self._controller._gate.epoch
        if self._task and self._finishing:
            await asyncio.wait({self._task})
        if epoch != self._controller._gate.epoch:
            raise Stopped("stopped before the scan began")

    def _acquire(self):
        if self._task:
            raise Busy("another scan is running")
        if self._controller.snapshot()["lnb_volts"]["value"] == 0:
            raise NotPossible("the LNB is off, so a scan would record only noise: "
                              "set its supply to 13 or 18 V first")
        return self._controller.acquire("scan")

    async def pause(self):
        """The current move still runs to its end; use the controller's stop() to stop it.
        The dish can be used again, and the scan be resumed, once it is at rest."""
        if not await self._end("paused", "paused by the operator"):
            raise NotPossible("no scan is running")

    async def cancel(self):
        """End the running scan, or the current one if it is paused. Its points are kept."""
        await self._end("cancelled", "cancelled by the operator")
        meta = self._scans.get(self._current)
        if meta and meta["state"] == "cancelled":
            return
        if not meta or meta["state"] != "paused":
            raise NotPossible("no scan is running or paused")
        meta.update(state="cancelled", message="cancelled by the operator",
                    finished=time.time())
        self._message = meta["message"]
        self._publish()
        with _storing("the scan could not be saved"):
            await _in_thread(self._write_meta, meta)

    async def delete(self, id):
        meta = self._get(id)
        if meta["state"] == "running" or id == self._current and self._task:
            raise NotPossible("a running scan cannot be deleted")
        with _storing("the scan could not be deleted"):
            await _in_thread(shutil.rmtree, self._path(id))
        self._scans.pop(id, None)
        if self._current == id:
            self._current = None
            self._publish()

    async def _end(self, state, message):
        """End the running scan. Returns whether there was one."""
        await asyncio.sleep(0)  # a task cancelled before its first step would never run
        task = self._task
        if not task:
            return False
        if not self._finishing and not self._ending:
            self._ending = state, message
            task.cancel()
        await asyncio.wait({task})
        return self._ending is not None

    # Access

    def list(self):
        """All scans, the newest first."""
        return [self.meta(id) for id in sorted(self._scans, reverse=True)]

    def meta(self, id):
        meta = self._get(id)
        return meta | {"spec": dict(meta["spec"])}

    def points_path(self, id):
        self._get(id)
        return self._path(id) / "points.csv"

    def _get(self, id):
        if not isinstance(id, str) or not _ID.fullmatch(id) or id not in self._scans:
            raise UnknownScan("there is no such scan")
        return self._scans[id]

    def _path(self, id):
        return self._root / id

    def progress(self):
        """The running scan or the last one, None if there is none. `row` counts from 1."""
        meta = self._scans.get(self._current)
        if not meta:
            return None
        rows, done = meta["rows"], meta["rows_done"]
        running = meta["state"] == "running"
        position = min(rows, done + (self._fraction if running else 0))
        eta = None
        if meta["state"] in _ACTIVE:
            per_row = _row_time(ScanSpec(**meta["spec"]))
            if running and self._pace and done > self._pace[1]:
                per_row = self._pace[2] / (done - self._pace[1])
            eta = round((rows - position) * per_row)
        return {"id": meta["id"], "state": meta["state"], "row": min(done + 1, rows),
                "rows": rows, "percent": round(100 * position / rows, 1), "eta_s": eta,
                "message": self._message}

    async def subscribe(self):
        """Yields the progress, the points of the current row so far, and what follows:

        {"type": "progress", "progress": progress()}
        {"type": "points", "id", "first", "points": [[row, ts, az, el, rf], ...]}
        {"type": "lagged"}: updates were lost, start again with the CSV file.

        `first` is the index of the first of these points in the scan. They replace
        everything from there on, as a row that is repeated is measured afresh.
        """
        queue = _Updates()
        self._queues.add(queue)
        queue.put({"type": "progress", "progress": self.progress()})
        if self._row_points:
            meta = self._scans[self._current]
            queue.put({"type": "points", "id": meta["id"], "first": meta["points"],
                       "points": list(self._row_points)})
        if self._closed:
            queue.close()
        try:
            async for update in queue:
                yield update
        finally:
            self._queues.discard(queue)

    def _publish(self):
        self._send({"type": "progress", "progress": self.progress()})

    def _send(self, update):
        for queue in self._queues:
            queue.put(update)

    # The scan itself

    def _launch(self, meta, spec, lease):
        self._current = meta["id"]
        self._ending, self._finishing = None, False
        self._message, self._fraction = "", 0.0
        self._row_points, self._unsaved = [], 0
        self._pace = None
        self._task = asyncio.create_task(self._run(meta, spec, lease))
        self._publish()

    async def _run(self, meta, spec, lease):
        state, message = "paused", ""
        try:
            await self._scan(meta, spec, lease)
            state, message = "done", "complete"
        except asyncio.CancelledError:
            state, message = self._ending or ("paused", "interrupted")
        except OSError as error:
            message = f"the points could not be saved: {error.strerror or error}"
        except (ControllerError, TransportError, ProtocolError) as error:
            message = str(error) or type(error).__name__
            try:
                lease.check()
            except LeaseEnded as ended:  # knows the reason better
                message = str(ended)
        except Exception as error:
            log.exception("the scan failed")
            message = f"internal error: {type(error).__name__}"
        finally:
            self._finishing = True
            lease.release()
        meta.update(state=state, message=message,
                    finished=None if state == "paused" else time.time())
        self._message = message
        try:
            await _in_thread(self._save_rest, meta)
        except OSError as error:
            log.warning("scan %s could not be saved: %s", meta["id"], error)
        self._controller.events.add("info" if self._ending or state == "done" else "warning",
                                    f"scan {meta['id']} {state}: {message}")
        self._task = None
        self._row_points, self._unsaved = [], 0
        self._publish()

    async def _scan(self, meta, spec, lease):
        # A move under way when a scan was resumed has ended: acquire() makes sure of it.
        started, first = self._clock.now(), meta["rows_done"]
        for row in range(first, meta["rows"]):
            for attempt in range(_ATTEMPTS):
                try:
                    await self._row(meta, spec, row, lease)
                    break
                except LinkDown:
                    raise
                except (TransportError, ProtocolError) as error:
                    if attempt == _ATTEMPTS - 1:
                        raise
                    log.warning("row %d is repeated: %s", row, error)
                    self._message = f"row {row + 1} is repeated: {error}"
                    await lease.wait_idle()
                    path = self.points_path(meta["id"])
                    await _in_thread(_truncate, path, meta["bytes"])
            size = await self._save(meta, sync=True)
            done = meta | {"rows_done": row + 1, "bytes": size,
                           "points": meta["points"] + len(self._row_points)}
            await _in_thread(self._write_meta, done)
            meta.update(done)
            self._row_points, self._unsaved = [], 0
            self._fraction = 0.0
            self._pace = started, first, self._clock.now() - started
            self._publish()

    async def _row(self, meta, spec, row, lease):
        elevation = spec.rows[row]
        self._row_points, self._unsaved, self._fraction = [], 0, 0.0
        self._message = f"row {row + 1} of {meta['rows']}, elevation {elevation} deg"
        self._publish()
        low, high = self._ends(spec) if spec.mode == "fast" else (spec.az_min, None)
        await lease.goto(az=low, el=elevation)
        await lease.wait_idle()
        await self._clock.sleep(_QUIET)
        el = round(await lease.read_el(), 2)
        if spec.mode == "fast":
            await self._sweep(meta, spec, row, el, high, lease)
        else:
            await self._steps(meta, spec, row, el, lease)

    def _ends(self, spec):
        """The azimuths a sweep goes from and to."""
        config = self._controller._config
        return (max(spec.az_min - _BEYOND, math.ceil(config.get("limits.az_min"))),
                min(spec.az_max + _BEYOND, math.floor(config.get("limits.az_max"))))

    async def _sweep(self, meta, spec, row, el, end, lease):
        """Read azimuth and RF in turn during one move to `end`. Each RF value gets the azimuth
        interpolated between the readings before and after it."""
        before = await self._timed(lease.read_az)
        await lease.move_az(end)
        batch, sent = [], self._clock.now()
        glitches, leaving, limit = 0, before[1] + 0.3, end - 1.0
        arriving = asyncio.ensure_future(lease.wait_idle())
        try:
            while not arriving.done():
                try:
                    at, rf = await self._timed(lease.read_rf)
                    after = await self._timed(lease.read_az)
                    glitches = 0
                except LinkDown:
                    raise
                except (TransportError, ProtocolError):
                    glitches += 1
                    if glitches >= _GLITCHES:
                        raise
                    before = None
                    continue
                if before and after[1] > leaving:
                    share = (at - before[0]) / (after[0] - before[0])
                    az = before[1] + share * (after[1] - before[1])
                    if spec.az_min - 0.5 <= az <= spec.az_max + 0.5:
                        batch.append([row, round(time.time(), 3), round(az, 2), el, rf])
                    elif az > spec.az_max:
                        break  # past the region
                    if after[1] >= limit and after[1] - before[1] < 0.15:
                        break  # at the end; what follows would be the same point again
                before = after
                if self._clock.now() - sent >= _BATCH_PERIOD:
                    self._show(meta, spec, batch)
                    batch, sent = [], self._clock.now()
                await self._clock.sleep(0.005)  # leaves some of the CPU to others
            self._show(meta, spec, batch)
            await arriving
        finally:
            arriving.cancel()
            await asyncio.gather(arriving, return_exceptions=True)

    async def _timed(self, read):
        """(time in the middle of the reading, value)"""
        started = self._clock.now()
        value = await read()
        return (started + self._clock.now()) / 2, value

    async def _steps(self, meta, spec, row, el, lease):
        batch, sent = [], self._clock.now()
        for az in spec.stops:
            if az != spec.az_min:
                await lease.move_az(az)
                await lease.wait_idle()
            until = self._clock.now() + spec.settle_s
            while (left := until - self._clock.now()) > 0:
                await self._clock.sleep(min(left, 0.5))
                lease.check()
            levels = [await lease.read_rf() for _ in range(spec.samples)]
            position = round(await lease.read_az(), 2)
            batch.append([row, round(time.time(), 3), position, el,
                          round(statistics.fmean(levels), 1)])
            if self._clock.now() - sent >= _BATCH_PERIOD:
                self._show(meta, spec, batch)
                await self._save(meta)  # rows can take many minutes
                batch, sent = [], self._clock.now()
        self._show(meta, spec, batch)

    def _show(self, meta, spec, batch):
        """Hand new points to the subscribers and keep them for the file."""
        if not batch:
            return
        first = meta["points"] + len(self._row_points)
        self._row_points += batch
        self._unsaved += len(batch)
        self._fraction = min(1.0, max(0.0, (batch[-1][2] - spec.az_min)
                                      / (spec.az_max - spec.az_min)))
        self._send({"type": "points", "id": meta["id"], "first": first, "points": batch})
        self._publish()

    # Files

    async def _save(self, meta, sync=False):
        """Append the points that are not in the file yet; returns its size."""
        lines = self._unsaved_lines()
        self._unsaved = 0
        return await _in_thread(_append, self._path(meta["id"]) / "points.csv", lines, sync)

    def _unsaved_lines(self):
        points = self._row_points[len(self._row_points) - self._unsaved:]
        return "".join(",".join(map(str, point)) + "\n" for point in points)

    def _save_rest(self, meta):
        self._write_meta(meta)
        if self._unsaved:
            _append(self._path(meta["id"]) / "points.csv", self._unsaved_lines(), True)

    def _create(self, meta):
        path = self._path(meta["id"])
        path.mkdir(parents=True)
        try:
            _append(path / "points.csv", HEADER, True)
            self._write_meta(meta)
        except OSError:
            shutil.rmtree(path, ignore_errors=True)
            raise

    def _write_meta(self, meta):
        path = self._path(meta["id"]) / "meta.json"
        new = path.with_suffix(".new")
        with open(new, "w") as file:
            json.dump(meta, file, indent=1)
            file.flush()
            os.fsync(file.fileno())
        os.replace(new, path)


class _Updates:
    """Updates for one subscriber."""

    def __init__(self):
        self.entries = deque()
        self._ready = asyncio.Event()
        self._closed = False

    def put(self, update):
        if len(self.entries) >= _QUEUE_SIZE:
            self.entries.clear()
            self.entries.append({"type": "lagged"})
        self.entries.append(update)
        self._ready.set()

    def close(self):
        self._closed = True
        self._ready.set()

    async def __aiter__(self):
        while True:
            while self.entries:
                yield self.entries.popleft()
            if self._closed:
                return
            self._ready.clear()
            await self._ready.wait()


@contextlib.contextmanager
def _storing(failure):
    try:
        yield
    except OSError as error:
        raise StorageError(f"{failure}: {error.strerror or error}") from error


async def _in_thread(function, *args):
    """Run it off the event loop, as an SD card can block for long. If the caller is
    cancelled it is still waited for, so that nothing writes behind its back."""
    task = asyncio.ensure_future(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()
        raise


def _append(path, text, sync):
    with open(path, "a", newline="") as file:
        file.write(text)
        file.flush()
        if sync:
            os.fsync(file.fileno())
        return file.tell()


def _truncate(path, size):
    """Cut the file to the rows that are complete."""
    if os.path.getsize(path) < size:
        raise OSError("points.csv is shorter than when it was saved")
    with open(path, "r+b") as file:
        file.truncate(size)
        os.fsync(file.fileno())


def _cut_off_partial_line(path):
    data = path.read_bytes()
    if not data.endswith(b"\n"):
        _truncate(path, data.rfind(b"\n") + 1)
