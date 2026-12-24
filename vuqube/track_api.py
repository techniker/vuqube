"""The routes for finding and tracking satellites with data from CelesTrak."""
from aiohttp import web

from .api import ApiError, read_fields, to_completion
from .catalog import GROUPS, CatalogError, UnknownSatellite, summary

MAX_HOURS = 72


def add_track_routes(app, tracker):
    app.add_routes(TrackApi(tracker).routes())


async def _with_catalog(coroutine):
    try:
        return await to_completion(coroutine)
    except UnknownSatellite as error:
        raise ApiError(404, "unknown_satellite", str(error)) from None
    except CatalogError as error:
        raise ApiError(502, "catalog", str(error)) from None


def _number(text):
    if not (text.isascii() and text.isdigit() and len(text) <= 9 and int(text) > 0):
        raise ApiError(400, "invalid", "a catalogue number has 1 to 9 digits")
    return int(text)


def _listing(found):
    records, source, message = found
    return web.json_response({"results": [summary(record) for record in records],
                              "source": source, "message": message})


class TrackApi:
    def __init__(self, tracker):
        self.tracker = tracker

    def routes(self):
        return [
            web.get("/api/track/search", self.search),
            web.get("/api/track/groups", self.groups),
            web.get("/api/track/groups/{id}", self.group),
            web.get("/api/track/passes/{id}", self.passes),
            web.get("/api/track/state", self.state),
            web.post("/api/track/start", self.start),
            web.post("/api/track/stop", self.stop),
        ]

    async def search(self, request):
        tracker = self.tracker
        return _listing(await _with_catalog(
            tracker.work(tracker.catalog.search, request.query.get("q", ""))))

    async def groups(self, request):
        return web.json_response({"groups": self.tracker.catalog.groups()})

    async def group(self, request):
        id = request.match_info["id"]
        if id not in GROUPS:
            raise ApiError(404, "not_found", "there is no such group")
        return _listing(await _with_catalog(
            self.tracker.work(self.tracker.catalog.group, id)))

    async def passes(self, request):
        number = _number(request.match_info["id"])
        hours = request.query.get("hours", "24")
        if not (hours.isascii() and hours.isdigit() and len(hours) <= 3
                and 1 <= int(hours) <= MAX_HOURS):
            raise ApiError(400, "invalid", f"hours must be a whole number from 1 to {MAX_HOURS}")
        return web.json_response(await _with_catalog(
            self.tracker.passes(number, int(hours))))

    async def start(self, request):
        body = await read_fields(request, {"id": int})
        await _with_catalog(self.tracker.start(_number(str(body["id"]))))
        return web.json_response({"ok": True})

    async def stop(self, request):
        await to_completion(self.tracker.stop())
        return web.json_response({"ok": True})

    async def state(self, request):
        return web.json_response(self.tracker.state())
