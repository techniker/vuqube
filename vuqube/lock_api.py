"""The routes for locking onto TV satellites."""
from aiohttp import web

from .api import NUMBER, read_fields, to_completion


def add_lock_routes(app, satlock):
    """Add the routes for a SatLock."""
    app.add_routes(LockApi(satlock).routes())


class LockApi:
    def __init__(self, satlock):
        self.satlock = satlock

    def routes(self):
        return [
            web.get("/api/tv", self.satellites),
            web.get("/api/tv/state", self.state),
            web.post("/api/tv/lock", self.lock),
            web.post("/api/tv/cancel", self.cancel),
        ]

    async def satellites(self, request):
        return web.json_response(self.satlock.satellites())

    async def state(self, request):
        return web.json_response(self.satlock.state())

    async def lock(self, request):
        body = await read_fields(request, {"longitude": NUMBER}, {"volts": int, "tone": bool})
        await to_completion(self.satlock.lock(**body))
        return web.json_response({"ok": True, "setup": self.satlock.state()["setup"]})

    async def cancel(self, request):
        await read_fields(request)
        await to_completion(self.satlock.cancel())
        return web.json_response({"ok": True})
