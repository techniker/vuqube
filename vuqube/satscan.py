"""Satellite scans: the geostationary arc, peaks in a scan, and alignment.

Two azimuth frames meet here. The compass azimuth is from north, clockwise. The
dish azimuth is what the dish reports, clockwise as well, from the coax connector:
compass = (heading_offset + dish) mod 360. The elevation the dish reports is
dish = true + el_offset. On a tilted base both change, see orientation.Pose.

A satellite named here is matched by its position only, hence a "candidate".
"""
import csv
import json
import math
import os
from typing import NamedTuple

from .lnb import check_transponder
from .orientation import NOT_ALIGNED, Orientation, Pose

CHANNELS = "tuner does not respond"
_SHIPPED = os.path.join(os.path.dirname(__file__), "satellites.json")
_RADIUS_RATIO = 0.15127  # Earth radius / geostationary orbit radius
_LINK_DEG = 1.7          # points this close are neighbours, more if rows are far apart
_MIN_POINTS = 3


class Peak(NamedTuple):
    """An RF source in the dish frame. `level` is its height above the background."""
    az: float
    el: float
    level: float
    snr: float
    points: int


class Alignment(NamedTuple):
    heading_offset: float
    el_offset: float
    lat: float
    lon: float
    tilt: float = 0.0
    tilt_az: float = 0.0
    el_reference: str | None = None
    el_slope: float = 0.0

    @property
    def pose(self):
        return Pose(self.heading_offset, self.el_offset, self.tilt, self.tilt_az,
                    self.el_reference, self.el_slope)


class Candidate(NamedTuple):
    name: str
    longitude: float
    distance_deg: float
    label: str = "candidate"


def look_angles(lat, lon, sat_lon):
    """Compass azimuth and elevation of a geostationary satellite, in degrees."""
    latitude, east = math.radians(lat), math.radians(sat_lon - lon)
    cosine = max(-1.0, min(1.0, math.cos(latitude) * math.cos(east)))
    elevation = math.atan2(cosine - _RADIUS_RATIO, math.sqrt(1 - cosine * cosine))
    azimuth = math.atan2(math.sin(east), -math.sin(latitude) * math.cos(east))
    return math.degrees(azimuth) % 360, math.degrees(elevation)


def _wrap_longitude(deg):
    return (deg + 180) % 360 - 180


def arc(lat, lon, min_el=17.0, step=1.0):
    """The arc above `min_el` as (sat_lon, compass_az, el), from east to west."""
    result = []
    for index in range(int(180 / step) + 1):
        sat_lon = _wrap_longitude(lon + 90 - index * step)
        az, el = look_angles(lat, lon, sat_lon)
        if el >= min_el:
            result.append((round(sat_lon, 3), az, el))
    return result


def _vector(az, el):
    az, el = math.radians(az), math.radians(el)
    flat = math.cos(el)
    return flat * math.cos(az), flat * math.sin(az), math.sin(el)


def _angles(x, y, z):
    return (math.degrees(math.atan2(y, x)) % 360,
            math.degrees(math.atan2(z, math.hypot(x, y))))


def _separation(az1, el1, az2, el2):
    """Angle on the sky between two directions, in degrees."""
    chord = math.dist(_vector(az1, el1), _vector(az2, el2))
    return math.degrees(2 * math.asin(min(1.0, chord / 2)))


def _median(ordered):
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _background(levels):
    """Median and standard deviation of what is not signal.

    Both come from the median and the MAD; what stands above them is left out and
    they are taken again, so that a crowded band does not count as noise.
    """
    ordered = sorted(levels)
    for _ in range(4):
        median = _median(ordered)
        # RF readings are whole numbers that jitter by one.
        sigma = max(1.0, 1.4826 * _median(sorted(abs(v - median) for v in ordered)))
        kept = [v for v in ordered if v <= median + 3 * sigma]
        if len(kept) == len(ordered):
            break
        ordered = kept
    return median, sigma


def find_peaks(points, min_snr):
    """The sources in `points`, each (dish_az, el, rf), strongest first.

    Points above the noise are taken from the highest down and join the highest
    neighbour. Two hills stay apart if the dip between them is deep enough.
    """
    points = list(points)
    if len(points) < _MIN_POINTS:
        return []
    median, sigma = _background([rf for _, _, rf in points])
    high = sorted(((rf - median, _vector(az, el)) for az, el, rf in points
                   if rf - median >= min_snr * sigma), reverse=True)
    # A wider reach than needed would step over the dip between two satellites.
    rows = sorted({round(el, 1) for _, el, _ in points})
    spacing = _median(sorted(b - a for a, b in zip(rows, rows[1:]))) if len(rows) > 1 else 0
    reach = 2 * math.sin(math.radians(max(_LINK_DEG, min(5.0, 1.2 * spacing))) / 2)
    cells, parent, top = {}, [], []

    def root(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for index, (excess, place) in enumerate(high):
        cell = tuple(int(math.floor(c / reach)) for c in place)
        near = set()
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for other in cells.get((cell[0] + dx, cell[1] + dy, cell[2] + dz), ()):
                        if math.dist(place, high[other][1]) <= reach:
                            near.add(root(other))
        cells.setdefault(cell, []).append(index)
        top.append(excess)
        if not near:
            parent.append(index)
            continue
        best = max(near, key=lambda i: top[i])
        parent.append(best)
        for other in near - {best}:
            if top[other] - excess < max(3 * sigma, 0.15 * top[other]):
                parent[other] = best

    groups = {}
    for index in range(len(high)):
        groups.setdefault(root(index), []).append(high[index])
    peaks = []
    for members in groups.values():
        if len(members) < _MIN_POINTS:
            continue
        height = members[0][0]
        # The centre of the upper part, which the noise and neighbours hardly move.
        core = [(excess - 0.4 * height, place) for excess, place in members
                if excess >= 0.5 * height]
        centre = [sum(weight * place[axis] for weight, place in core) for axis in range(3)]
        az, el = _angles(*centre)
        peaks.append(Peak(az, el, height, height / sigma, len(members)))
    return sorted(peaks, key=lambda p: p.level, reverse=True)


def align(peak, sat_lon, lat, lon):
    """The alignment that puts the satellite at `sat_lon` onto `peak`."""
    az, el = look_angles(lat, lon, sat_lon)
    return Alignment(round((az - peak.az) % 360, 2) % 360, round(peak.el - el, 2),
                     lat, lon)


def match(peak, alignment, satellites, beam_deg=3.0):
    """All satellites within a beam width of `peak`, nearest first.

    `satellites` are dicts with "name" and "longitude".
    """
    found = []
    for satellite in satellites:
        az, el = look_angles(alignment.lat, alignment.lon, satellite["longitude"])
        if el <= 0:
            continue
        distance = _separation(peak.az, peak.el, *alignment.pose.to_dish(az, el))
        if distance <= beam_deg:
            found.append(Candidate(satellite["name"], satellite["longitude"],
                                   round(distance, 2)))
    return sorted(found, key=lambda c: c.distance_deg)


def _read_list(path):
    with open(path, encoding="utf-8") as file:
        entries = json.load(file)["satellites"]
    result = []
    for e in entries:
        satellite = {"name": str(e["name"]), "longitude": float(e["longitude"])}
        if e.get("transponder") is not None:
            try:
                satellite["transponder"] = check_transponder(e["transponder"])
            except ValueError as error:
                raise ValueError(f"{satellite['name']}: {error}") from error
        result.append(satellite)
    if not all(-180 <= s["longitude"] <= 180 for s in result):
        raise ValueError("a longitude is outside -180 to 180")
    return result


def load_satellites(data_dir):
    """The user's list if there is one, else the shipped list; and what was wrong."""
    own = os.path.join(data_dir, "satellites.json")
    try:
        return _read_list(own), None
    except FileNotFoundError:
        return _read_list(_SHIPPED), None
    except (OSError, ValueError, KeyError, TypeError) as error:
        return _read_list(_SHIPPED), f"{own} is not usable, the shipped list is used ({error})"


def _read_points(path):
    """(az, el, rf) of each complete line of a scan's points.csv."""
    points = []
    try:
        with open(path, encoding="utf-8", newline="") as file:
            for line in file:
                if not line.endswith("\n"):
                    break  # cut off while being written
                try:
                    _, _, az, el, rf = next(csv.reader([line]))
                    point = float(az), float(el), float(rf)
                except (ValueError, StopIteration, csv.Error):
                    continue  # the header, or a damaged line
                if all(map(math.isfinite, point)):
                    points.append(point)
    except FileNotFoundError:
        pass
    return points


_NOT_ALIGNED = ("Not aligned: scan, then match a peak to a satellite you can name. "
                "No names are shown until then.")


class SatScan:
    def __init__(self, controller, scans, data_dir, orientation=None):
        self.orientation = orientation or Orientation(controller)
        self._controller = controller
        self._scans = scans
        self._data_dir = data_dir

    @property
    def _config(self):
        return self._controller._config  # the one last given to configure()

    def _site(self):
        site = self.orientation.site()
        return site and (site.lat, site.lon)

    def _alignment(self, site, pose=None):
        pose = pose or self.orientation.pointing()
        return pose and Alignment(pose.heading_offset, pose.el_offset, *site, *pose[2:])

    def _not_aligned(self):
        """Why there is no alignment."""
        problem = self.orientation.problem()
        return _NOT_ALIGNED if problem == NOT_ALIGNED else problem

    def plan(self, pose=None):
        """What a satellite scan would cover. `problem` says what is missing.

        Unaligned, the region is every azimuth at the elevations of the arc, to
        find the first peak; dish angles of satellites are then unknown (None).
        With `pose` this one counts, whatever the alignment is.
        """
        satellites, list_problem = load_satellites(self._data_dir)
        result = {"problem": None, "aligned": False, "arc": [], "satellites": [],
                  "within_reach": [], "out_of_reach": [], "region": None,
                  "satellites_problem": list_problem}
        site = self._site()
        if site is None:
            result["problem"] = self.orientation.site_problem()
            return result
        get = self._config.get
        limits = {key: get(f"limits.{key}")
                  for key in ("az_min", "az_max", "el_min", "el_max")}
        band = get("satscan.band_deg")
        alignment = self._alignment(site, pose)
        result["aligned"] = alignment is not None

        def place(az, el):
            entry = {"compass_az": round(az, 2), "el": round(el, 2),
                     "dish_az": None, "dish_el": None, "within_reach": None}
            dish_az, dish_el = (None, el) if alignment is None else \
                alignment.pose.to_dish(az, el)
            elevation_fits = limits["el_min"] <= dish_el <= limits["el_max"]
            if alignment is None:
                if not elevation_fits:
                    entry["within_reach"] = False
            else:
                entry.update(dish_az=round(dish_az, 2), dish_el=round(dish_el, 2),
                             within_reach=elevation_fits
                             and limits["az_min"] <= dish_az <= limits["az_max"])
            return entry

        track = arc(*site, min_el=0.0, step=0.5)
        result["arc"] = [{"longitude": sat_lon, **place(az, el)}
                         for sat_lon, az, el in track]
        for satellite in satellites:
            az, el = look_angles(*site, satellite["longitude"])
            if el <= 0:
                continue
            entry = {**satellite, **place(az, el)}
            result["satellites"].append(entry)
            if entry["within_reach"] is not None:
                key = "within_reach" if entry["within_reach"] else "out_of_reach"
                result[key].append(satellite["name"])

        azimuths, elevations = [], []
        for _, az, el in track:
            if alignment is not None:
                dish_az, el = alignment.pose.to_dish(az, el)
            if not limits["el_min"] - band <= el <= limits["el_max"] + band:
                continue
            if alignment is not None:
                # The band is an angle on the sky: wider in azimuth higher up.
                margin = band / math.cos(math.radians(el))
                # An arc just across 0/360 from the travel still reaches into it.
                near = [a for a in (dish_az - 360, dish_az, dish_az + 360)
                        if limits["az_min"] - margin <= a <= limits["az_max"] + margin]
                if not near:
                    continue
                azimuths += [a + d for a in near for d in (-margin, margin)]
            elevations.append(el)

        if elevations:
            def clip(value, axis):
                """A whole degree within the limits."""
                return max(math.ceil(limits[f"{axis}_min"]),
                           min(math.floor(limits[f"{axis}_max"]), value))
            low, high = (min(azimuths), max(azimuths)) if azimuths else (0, 360)
            result["region"] = {
                "az_min": clip(math.floor(low), "az"),
                "az_max": clip(math.ceil(high), "az"),
                "el_min": clip(math.floor(min(elevations) - band), "el"),
                "el_max": clip(math.ceil(max(elevations) + band), "el"),
            }
        if result["region"] is None:
            result["problem"] = ("The arc is out of the dish's reach at this site"
                                 + (" and alignment." if alignment else "."))
        elif alignment is None:
            result["problem"] = self._not_aligned()
        return result

    async def begin(self):
        """Start a scan of the planned region; ValueError if there is none."""
        plan = self.plan()
        if plan["region"] is None:
            raise ValueError(plan["problem"])
        from .scan import ScanSpec
        get = self._config.get
        return await self._scans.begin(ScanSpec(
            **plan["region"], mode=get("scan.mode"), el_step=get("scan.el_step"),
            az_step=get("scan.az_step"), settle_s=get("scan.settle_s"),
            samples=get("scan.samples")))

    def _peaks(self, scan_id):
        self._scans.meta(scan_id)  # raises for a scan that does not exist
        points = _read_points(self._scans.points_path(scan_id))
        return find_peaks(points, self._config.get("satscan.min_snr"))

    def evaluate(self, scan_id):
        """The peaks of a scan, with candidates if there are a site and an alignment.

        Takes a few seconds for a full sky on the Pi: call it in a thread. While
        a scan runs, the order of the peaks may still change.
        """
        peaks = self._peaks(scan_id)
        satellites, list_problem = load_satellites(self._data_dir)
        site = self._site()
        alignment = None if site is None else self._alignment(site)
        entries = []
        for index, peak in enumerate(peaks):
            entry = {"index": index, "az": round(peak.az, 2), "el": round(peak.el, 2),
                     "level": round(peak.level), "snr": round(peak.snr, 1),
                     "points": peak.points, "compass_az": None, "candidates": []}
            if alignment:
                entry["compass_az"] = round(
                    alignment.pose.to_compass(peak.az, peak.el)[0], 2)
                entry["candidates"] = [c._asdict() for c in match(
                    peak, alignment, satellites, self._config.get("satscan.beam_deg"))]
            entries.append(entry)
        problem = self.orientation.site_problem() if site is None else \
            None if alignment else self._not_aligned()
        return {"scan_id": scan_id, "problem": problem, "aligned": alignment is not None,
                "peaks": entries, "channels": CHANNELS,
                "satellites_problem": list_problem}

    def alignment_from(self, scan_id, peak_index, sat_lon):
        """The configuration changes that put `sat_lon` onto a peak. Saves nothing."""
        site = self._site()
        if site is None:
            raise ValueError(self.orientation.site_problem())
        peaks = self._peaks(scan_id)
        if not 0 <= peak_index < len(peaks):
            raise ValueError(f"there is no peak {peak_index} in this scan")
        if look_angles(*site, sat_lon)[1] <= 0:
            raise ValueError("that satellite is below the horizon at this site")
        found = align(peaks[peak_index], sat_lon, *site)
        if abs(found.el_offset) > 20:
            raise ValueError(f"that satellite does not fit this peak: the elevation "
                             f"would be off by {found.el_offset:.0f} deg")
        changes = {"orientation.heading_offset": found.heading_offset,
                   "orientation.el_offset": found.el_offset, "orientation.aligned": True}
        if self.orientation.uses_sensor():  # which would otherwise win
            changes["orientation.source"] = "manual"
        return {"heading_offset": found.heading_offset, "el_offset": found.el_offset,
                "changes": changes}
