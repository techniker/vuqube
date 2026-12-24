"""The motion sensor, placing help and the 3D scene: what they show, and their routes."""
import asyncio
import dataclasses
import time

from aiohttp import web

from .api import ApiError, read_fields, to_completion
from .satscan import arc, load_satellites, look_angles
from .tracking import Frame

PERIOD = 0.2            # s between two messages to a client
_PLACING_PERIOD = 0.5   # s; the satellites need not be worked out more often
_LIST_PERIOD = 10.0     # s; so the list of satellites is not read each time
_NEAR_EDGE = 10.0       # deg from the dead zone that a chosen satellite should keep
_ARC_EDGE = 5.0         # the same for the whole arc
_GOOD_TURN = 5.0        # deg; less is not worth turning the unit
_LEVEL = 3.0            # deg of tilt that count as level

_NO_DIRECTION = "Which way the unit faces is not known. "


def _half_turn(deg):
    return (deg + 180) % 360 - 180


class ImuView:
    """What the clients get to see. Reads only."""

    def __init__(self, controller, orientation, data_dir, satlock=None, tracker=None):
        self.orientation = orientation
        self._controller = controller
        self._data_dir = data_dir
        self._satlock, self._tracker = satlock, tracker
        self._sky = None       # (site, time, satellites, arc)
        self._placing = None   # (time, result)
        self._path = None, []  # (what it belongs to, path)

    def state(self):
        """GET /api/imu."""
        imu, now = self.orientation._imu, time.monotonic()
        if not self._placing or now - self._placing[0] > _PLACING_PERIOD:
            self._placing = now, self.placing()
        sample, gnss = (imu.sample, imu.gnss) if imu else (None, None)
        return {
            "info": dict(imu.info) if imu else {"model": None, "firmware": None, "port": None,
                                                "link": "off", "error": None},
            "sample": sample and dataclasses.asdict(sample),
            "readings": self.orientation.readings(),
            "gnss": gnss and dataclasses.asdict(gnss),
            **self.orientation.state(), "placing": self._placing[1]}

    def _sky_at(self, site):
        """([(name, longitude, compass_az, el)], [(compass_az, el)]) above the horizon."""
        now = time.monotonic()
        if not self._sky or self._sky[0] != site or now - self._sky[1] > _LIST_PERIOD:
            listed, _ = load_satellites(self._data_dir)
            places = [(s["name"], s["longitude"],
                       *look_angles(site.lat, site.lon, s["longitude"])) for s in listed]
            self._sky = (site, now, [p for p in places if p[3] > 0],
                         [(az, el) for _, az, el in arc(site.lat, site.lon, 0.0, 2.0)])
        return self._sky[2:]

    def placing(self, longitude=None):
        """How to turn the unit so that its dead zone is out of the way.

        `turn` is clockwise from above. Turning the base clockwise turns all that the dish
        looks at with it, so its zero has to come to lie opposite the target.
        """
        orientation = self.orientation
        pose, quality = orientation.best()
        site = orientation.site()
        result = {"problem": None, "dead_zone": None, "level": self._level(pose, quality),
                  "satellites": [], "target": None, "turn": None, "ok": None,
                  "quality": quality,
                  "settling": quality == "live" and orientation.settling(), "heading_offset": pose and pose.heading_offset}

        def answer(message, problem=False):
            return result | {"message": message, "problem": message if problem else None}
        if pose is None:
            return answer(_NO_DIRECTION + (orientation.problem() or "Is the dish connected?"),
                          True)
        frame = Frame.of(self._controller._config, site or _NOWHERE, pose)
        low, high, el_low, el_high = frame.limits
        result["dead_zone"] = {"from": round((pose.heading_offset + high) % 360, 1),
                               "to": round((pose.heading_offset + low) % 360, 1)}
        if site is None:
            return answer(orientation.site_problem(), True)

        def reach(compass_az, el):
            """(deg of azimuth to the dead zone, whether the elevation fits)"""
            az, el = pose.to_dish(compass_az, el)
            if az > (high + low + 360) / 2:  # nearer to the lower edge
                az -= 360
            elif az < (high + low - 360) / 2:
                az += 360
            return min(az - low, high - az), el_low <= el <= el_high
        satellites, track = self._sky_at(site)
        for name, east, az, el in satellites:
            margin, fits = reach(az, el)
            reason = "elevation" if not fits else "dead_zone" if margin < 0 else None
            result["satellites"].append({
                "name": name, "longitude": east, "compass_az": round(az, 1),
                "el": round(el, 1), "ok": reason is None, "reason": reason,
                "margin": round(margin, 1)})

        chosen = None
        if longitude is not None:
            chosen = next((p for p in satellites if abs(p[1] - longitude) < 0.01), None) or \
                (f"The satellite at {longitude:g}", longitude,
                 *look_angles(site.lat, site.lon, longitude))
            name, east, aim, el = chosen
            result["target"] = {"name": name, "longitude": east, "compass_az": round(aim, 1),
                                "el": round(el, 1)}
            margin, fits = reach(aim, el)
            if not fits:
                result["ok"] = False
                return answer(f"{name} stands {el:.1f} deg high, out of reach of the dish: "
                              "turning the unit does not help.")
            result["ok"] = margin >= _NEAR_EDGE
        else:
            margins = [margin for margin, fits in (reach(*place) for place in track) if fits]
            if not margins:
                result["ok"] = False
                return answer("No part of the arc of the satellites is within reach at this "
                              "site.")
            result["ok"] = min(margins) >= _ARC_EDGE
            aim = 180.0 if site.lat >= 0 else 0.0
        middle = (low + high + 360) / 2  # of the dead zone, dish angle
        turn = _half_turn(aim + 180 - middle - pose.heading_offset)
        result["turn"] = round(turn, 1)
        rough = "" if quality != "live" else " Hold it still for an exact value." \
            if result["settling"] else \
            f" The compass is only good to about {orientation.live_accuracy():g} deg here."
        subject = chosen[0] if chosen else "The arc of the satellites"
        advice = f"urn the unit {abs(turn):.0f} deg {'clockwise' if turn > 0 else 'counter-clockwise'}, seen from above."
        if result["ok"]:
            return answer(f"{subject} is clear of the dead zone. " + (
                "The unit stands well." if abs(turn) < _GOOD_TURN else
                "It can stay. For the most room, t" + advice) + rough)
        return answer(f"{subject} is in the dead zone or close to it. T{advice}{rough}")

    def _level(self, pose, quality):
        if quality == "calibrated":
            tilt, direction, partial = pose.tilt, pose.tilt_az, False
        elif live := self.orientation.live():
            tilt, direction, partial = live["tilt"], live["tilt_az"], live["partial"]
        else:
            return None
        return {"tilt": round(tilt, 1), "direction": round(direction, 1), "ok": tilt <= _LEVEL,
                "partial": partial}

    async def scene(self):
        """GET /api/scene."""
        orientation, config = self.orientation, self._controller._config
        pose, site = orientation.best()[0], orientation.site()
        satellites, track = self._sky_at(site) if site else ([], [])
        target, path = None, []
        lock = self._satlock.state() if self._satlock else None
        tracking = self._tracker.state() if self._tracker else None
        if tracking and tracking["now"]:
            now = tracking["now"]
            target = {"kind": "track", "name": tracking["satellite"]["name"],
                      **{key: now[key] for key in ("compass_az", "el", "range_km")}}
            belongs = site, tracking["satellite"]["id"], tracking["ends"]
            if self._path[0] != belongs:
                self._path = belongs, await self._tracker.path()
            path = self._path[1]
        elif site and lock and lock["satellite"] and lock["state"] not in ("idle", "failed"):
            az, el = look_angles(site.lat, site.lon, lock["satellite"]["longitude"])
            target = {"kind": "tv", "name": lock["satellite"]["name"],
                      "compass_az": round(az, 2), "el": round(el, 2), "range_km": None}
        return {
            "satellites": [{"name": name, "longitude": east, "compass_az": round(az, 1),
                            "el": round(el, 1)} for name, east, az, el in satellites],
            "arc": [[round(az, 1), round(el, 1)] for az, el in track],
            "target": target, "path": path,
            "limits": {key: config.get(f"limits.{key}")
                       for key in ("az_min", "az_max", "el_min", "el_max")},
            "beam_deg": config.get("satscan.beam_deg"),
            "heading_offset": pose and pose.heading_offset, "el_offset": pose and pose.el_offset}

    async def updates(self):
        while True:
            yield self.state()
            await asyncio.sleep(PERIOD)


class _Nowhere:
    lat = lon = 0.0


_NOWHERE = _Nowhere()


def add_imu_routes(app, view):
    app.add_routes(ImuApi(view).routes())


class ImuApi:
    def __init__(self, view):
        self.view = view

    def routes(self):
        return [
            web.get("/api/imu", self.state),
            web.get("/api/imu/placing", self.placing),
            web.post("/api/imu/calibrate", self.calibrate),
            web.post("/api/imu/calibration", self.full_calibration),
            web.post("/api/imu/cancel", self.cancel),
            web.post("/api/imu/refine", self.refine),
            web.get("/api/scene", self.scene),
        ]

    async def state(self, request):
        return web.json_response(self.view.state())

    async def placing(self, request):
        text, longitude = request.query.get("longitude"), None
        if text:
            try:
                longitude = float(text)
            except ValueError:
                longitude = 999
            if not -180 <= longitude <= 180:
                raise ApiError(400, "invalid", "longitude must be a number from -180 to 180")
        return web.json_response(self.view.placing(longitude))

    async def calibrate(self, request):
        await read_fields(request)
        self.view.orientation.start_run()
        return web.json_response({"ok": True})

    async def full_calibration(self, request):
        await read_fields(request)
        self.view.orientation.start_run(full=True)
        return web.json_response({"ok": True})

    async def cancel(self, request):
        await read_fields(request)
        self.view.orientation.cancel()
        return web.json_response({"ok": True})

    async def refine(self, request):
        await read_fields(request)
        self.view.orientation.refine()
        return web.json_response({"ok": True})

    async def scene(self, request):
        return web.json_response(await to_completion(self.view.scene()))
