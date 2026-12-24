"""The routes for sky scans and satellite scans."""
import asyncio
import dataclasses

from aiohttp import web

from .api import NUMBER, ApiError, read_fields, read_object, to_completion
from .scan import ScanSpec, UnknownScan, estimate


def add_scan_routes(app, scans, satscans=None):
    """Add the routes for a ScanEngine and, if given, a SatScan."""
    app.add_routes(ScanApi(scans).routes())
    if satscans:
        app.add_routes(SatScanApi(scans, satscans).routes())


def _known(scans, request):
    """The metadata of the scan that the path names, or 404."""
    try:
        return scans.meta(request.match_info["id"])
    except UnknownScan as error:
        raise ApiError(404, error.code, str(error)) from None


class ScanApi:
    def __init__(self, scans):
        self.scans = scans

    def routes(self):
        return [
            web.get("/api/scans", self.list),
            web.post("/api/scans", self.begin),
            web.post("/api/scans/estimate", self.estimate),
            web.get("/api/scans/{id}", self.meta),
            web.delete("/api/scans/{id}", self.delete),
            web.get("/api/scans/{id}/points.csv", self.points),
            web.post("/api/scans/{id}/pause", self.pause),
            web.post("/api/scans/{id}/resume", self.resume),
            web.post("/api/scans/{id}/cancel", self.cancel),
        ]

    async def _spec(self, request):
        return ScanSpec.from_dict(await read_object(request), self.scans._controller._config)

    async def list(self, request):
        return web.json_response({"scans": self.scans.list(),
                                  "progress": self.scans.progress()})

    async def estimate(self, request):
        """What a scan would take. Nothing is started."""
        spec = await self._spec(request)
        return web.json_response({"seconds": round(estimate(spec)), "rows": len(spec.rows),
                                  "spec": dataclasses.asdict(spec)})

    async def begin(self, request):
        spec = await self._spec(request)
        id = await to_completion(self.scans.begin(spec))
        return web.json_response(self.scans.meta(id), status=201)

    async def meta(self, request):
        return web.json_response(_known(self.scans, request))

    async def points(self, request):
        id = _known(self.scans, request)["id"]
        return web.FileResponse(self.scans.points_path(id), headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="scan-{id}.csv"'})

    def _current(self, request):
        """Pause and cancel act on the current scan, so the path must name that one."""
        id = _known(self.scans, request)["id"]
        progress = self.scans.progress()
        if not progress or progress["id"] != id:
            raise ApiError(409, "scan_state", "this is not the current scan")
        return id

    async def pause(self, request):
        id = self._current(request)
        await to_completion(self.scans.pause())
        return web.json_response(self.scans.meta(id))

    async def resume(self, request):
        id = _known(self.scans, request)["id"]
        await to_completion(self.scans.resume(id))
        return web.json_response(self.scans.meta(id))

    async def cancel(self, request):
        id = self._current(request)
        await to_completion(self.scans.cancel())
        return web.json_response(self.scans.meta(id))

    async def delete(self, request):
        id = _known(self.scans, request)["id"]
        await to_completion(self.scans.delete(id))
        return web.json_response({"ok": True})


class SatScanApi:
    def __init__(self, scans, satscans):
        self.scans = scans
        self.satscans = satscans

    def routes(self):
        return [
            web.get("/api/satscan", self.plan),
            web.post("/api/satscan", self.begin),
            web.get("/api/satscan/{id}", self.evaluate),
            web.post("/api/satscan/{id}/align", self.align),
        ]

    async def plan(self, request):
        return web.json_response(self.satscans.plan())

    async def begin(self, request):
        id = await to_completion(self.satscans.begin())
        return web.json_response(self.scans.meta(id), status=201)

    async def evaluate(self, request):
        # Seconds of computing for a full sky on a Pi Zero, so not on the event loop.
        id = _known(self.scans, request)["id"]
        return web.json_response(await asyncio.to_thread(self.satscans.evaluate, id))

    async def align(self, request):
        """The configuration changes for an alignment. The client saves them."""
        id = _known(self.scans, request)["id"]
        body = await read_fields(request, {"peak": int, "longitude": NUMBER})
        return web.json_response(await asyncio.to_thread(
            self.satscans.alignment_from, id, body["peak"], body["longitude"]))
