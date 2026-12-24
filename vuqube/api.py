"""The HTTP and WebSocket API, and the static files of the web console."""
import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import WSCloseCode, web

from .config import SCHEMA, ConfigError
from .errors import (BackupFailed, ControllerError, Locked, OutOfLimits,
                     PowerSwitchFailed, Unreachable)
from .protocol import ProtocolError
from .transport import CommandTimeout, LinkDown

log = logging.getLogger(__name__)

WEB = Path(__file__).parent / "web"
COOKIE = "vuqube_session"
COOKIE_AGE = 30 * 24 * 3600  # s
MAX_BODY = 64 * 1024  # bytes
FAILURES, FAILURE_PERIOD = 5, 60  # wrong tokens per address, s
MAX_ADDRESSES = 1000
NEEDS_RESTART = ("serial.", "access.host", "access.port")

# A stored secret must not go to a place that somebody who does not know it has chosen.
# The URL of the power switch is a secret as a whole, so it needs no such rule.
_SENT_TO = {"mqtt.password": ("mqtt.host", "mqtt.port", "mqtt.tls")}

NUMBER = (int, float)
_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# Every other ControllerError is a conflict with what the dish is doing: 409.
_STATUS = ((OutOfLimits, 400), (Locked, 423), (Unreachable, 503), (BackupFailed, 500),
           (PowerSwitchFailed, 502))


class ConfigStore:
    """The configuration in use, its file, and who must hear of changes.

    `listeners` are called with the new Config; they may return an awaitable.
    """

    def __init__(self, config, path):
        self.config = config
        self.path = path
        self.listeners = []
        self._started_with = config
        self._lock = asyncio.Lock()

    async def apply(self, changes):
        """Save `changes`, then tell the listeners. ConfigError or OSError: no change."""
        async with self._lock:
            new = self.config.update(changes)
            token = new.get("access.token")
            if "access.token" in changes and not (
                    token and token.isascii() and token.isprintable() and " " not in token):
                raise ConfigError({"access.token": "must be letters, digits and signs "
                                                   "without spaces, and not empty"})
            for secret, places in _SENT_TO.items():
                moved = [key for key in places if new.get(key) != self.config.get(key)]
                if moved and self.config.get(secret) and secret not in changes:
                    raise ConfigError({secret: "must be entered again, because this changes "
                                               "where it is sent: " + ", ".join(moved)})
            await asyncio.to_thread(new.save, self.path)
            self.config = new
            for listener in self.listeners:
                result = listener(new)
                if result is not None:
                    await result

    def restart_required(self):
        """The changed keys that take effect only after a restart."""
        return [key for key in SCHEMA if key.startswith(NEEDS_RESTART)
                and self.config.get(key) != self._started_with.get(key)]

    def view(self):
        return {"config": self.config.public(), "restart_required": self.restart_required()}


class ApiError(Exception):
    """An answer other than success. `extra` is added to its JSON object."""

    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


def _translate(error):
    """The ApiError for what a handler raised, or None if it is unexpected."""
    match error:
        case ApiError():
            return error
        case ConfigError() if "file" in error.errors:
            return ApiError(500, "not_saved", error.errors["file"])
        case ConfigError():
            return ApiError(400, "invalid", str(error), errors=error.errors)
        case ControllerError():
            status = next((status for kind, status in _STATUS if isinstance(error, kind)), 409)
            return ApiError(status, error.code, str(error))
        case LinkDown():
            return ApiError(503, "link_down", str(error))
        case CommandTimeout():
            return ApiError(503, "timeout", str(error))
        case ProtocolError():
            return ApiError(502, "bad_reply", "the dish gave an unexpected reply")
        case ValueError():
            return ApiError(400, "invalid", str(error))
        case web.HTTPException():
            return ApiError(error.status, error.reason.lower().replace(" ", "_"), error.reason)
    return None


async def read_object(request):
    """The JSON object in the body of a request; an empty body counts as {}."""
    data = await request.read()
    try:
        body = json.loads(data) if data.strip() else {}
    except (ValueError, RecursionError):
        raise ApiError(400, "invalid", "the body is not valid JSON") from None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid", "the body must be a JSON object")
    return body


async def read_fields(request, required=None, optional=None):
    """The JSON object of a request, checked against {name: type or types}."""
    required, optional = required or {}, optional or {}
    body = await read_object(request)
    known = required | optional
    errors = {name: "is required" for name in required if name not in body}
    for name, value in body.items():
        if name not in known:
            errors[name] = "unknown field"
        elif not isinstance(value, known[name]) or \
                isinstance(value, bool) and known[name] is not bool:
            errors[name] = "has the wrong type"
    if errors:
        text = "; ".join(f"{name}: {problem}" for name, problem in errors.items())
        raise ApiError(400, "invalid", text, errors=errors)
    return body


async def to_completion(coroutine):
    """Await it, but let it run on if the request is cancelled."""
    task = asyncio.create_task(coroutine)
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    return await asyncio.shield(task)


class Api:
    def __init__(self, controller, store, scans=None, satlock=None, tracker=None, imu=None):
        self.controller = controller
        self.store = store
        self.scans = scans
        self.satlock = satlock
        self.tracker = tracker
        self.imu = imu  # an ImuView
        self._failures = {}  # address: times of its last wrong tokens, oldest address first
        self._sockets = set()

    def routes(self):
        return [
            web.get("/api/status", self.status),
            web.get("/api/config", self.get_config),
            web.patch("/api/config", self.patch_config),
            web.get("/api/schema", self.schema),
            web.get("/api/log", self.log),
            web.get("/api/ws", self.socket),
            web.post("/api/login", self.login),
            web.post("/api/goto", self.goto),
            web.post("/api/nudge", self.nudge),
            web.post("/api/stop", self.stop),
            web.post("/api/lnb", self.lnb),
            web.post("/api/tune", self.tune),
            web.post("/api/raw", self.raw),
            web.post("/api/unlock", self.unlock),
            web.post("/api/lock", self.lock),
            web.post("/api/ack", self.ack),
            web.post("/api/emergency-off", self.emergency_off),
            # Keeps the static files out of /api. More specific routes come first.
            web.route("*", "/api{rest:(/.*)?}", self.nowhere),
        ]

    # Access

    def _session(self):
        """What the cookie holds: proof of the token, but not the token."""
        token = self.store.config.get("access.token").encode()
        return hmac.new(token, b"vuqube session", hashlib.sha256).hexdigest()

    def _is_token(self, text):
        token = self.store.config.get("access.token").encode()
        return bool(token) and hmac.compare_digest(
            token, text.encode("utf-8", "surrogatepass"))

    def _check_token(self, request, token):
        """Raise 401 for a wrong token, or 429 after too many of them.

        The right one is always accepted: nobody may keep the owner from stopping the dish.
        """
        if self._is_token(token):
            self._failures.pop(request.remote, None)
            return
        now = time.monotonic()
        times = self._failures.pop(request.remote, None) or deque(maxlen=FAILURES)
        limited = len(times) == FAILURES and times[0] > now - FAILURE_PERIOD
        if not limited:
            times.append(now)
        self._failures[request.remote] = times
        if len(self._failures) > MAX_ADDRESSES:
            del self._failures[next(iter(self._failures))]
        if limited:
            raise ApiError(429, "too_many_attempts", "too many wrong tokens, wait a minute")
        raise ApiError(401, "unauthorized", "wrong access token")

    def _authorise(self, request):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            return self._check_token(request, token.strip())
        cookie = request.cookies.get(COOKIE, "").encode("utf-8", "surrogatepass")
        if not self.store.config.get("access.token") or \
                not hmac.compare_digest(self._session().encode(), cookie):
            raise ApiError(401, "unauthorized", "a valid access token is needed")

    def _is_public(self, request):
        """Only login, static files, and paths outside /api that lead nowhere."""
        match = request.match_info
        if match.http_exception is not None:
            return not request.path.startswith("/api")
        return match.handler in (self.login, self.index) or \
            isinstance(match.route.resource, web.StaticResource)

    @web.middleware
    async def middleware(self, request, handler):
        try:
            if not self._is_public(request):
                self._authorise(request)
            if request.method not in ("GET", "HEAD") and \
                    request.content_type != "application/json":
                raise ApiError(415, "content_type", "send Content-Type: application/json")
            return await handler(request)
        except Exception as error:
            known = _translate(error)
            if known is None:
                log.exception("%s %s failed", request.method, request.path)
                known = ApiError(500, "internal", "internal error, see the log of the service")
            return web.json_response({"error": known.code, "message": str(known)} | known.extra,
                                     status=known.status)

    @staticmethod
    async def add_headers(request, response):
        response.headers.update(_HEADERS)
        response.headers["Cache-Control"] = \
            "no-store" if request.path.startswith("/api") else "no-cache"

    def _set_cookie(self, request, response):
        response.set_cookie(COOKIE, self._session(), max_age=COOKIE_AGE, httponly=True,
                            samesite="Strict", secure=request.secure)

    async def login(self, request):
        body = await read_fields(request, {"token": str})
        self._check_token(request, body["token"])
        response = web.json_response({"ok": True})
        self._set_cookie(request, response)
        return response

    async def index(self, request):
        return web.FileResponse(WEB / "index.html")

    async def nowhere(self, request):
        raise ApiError(404, "not_found", "there is no such route")

    # State and configuration

    async def status(self, request):
        return web.json_response(self.controller.snapshot())

    async def log(self, request):
        return web.json_response(self._logs())

    def _logs(self):
        return {"events": self.controller.events.recent(),
                "console": self.controller.console.recent()}

    async def schema(self, request):
        return web.json_response(SCHEMA)

    async def get_config(self, request):
        return web.json_response(self.store.view())

    async def patch_config(self, request):
        changes = await read_object(request)
        before = self.store.config.get("access.token")
        try:
            await to_completion(self.store.apply(changes))
        except OSError as error:
            raise ApiError(500, "not_saved",
                           f"the configuration could not be saved: {error.strerror}") from error
        response = web.json_response(self.store.view())
        if self.store.config.get("access.token") != before:
            await self.close_sockets()  # they were opened with the old token
            if COOKIE in request.cookies:
                self._set_cookie(request, response)
        return response

    # The dish

    async def goto(self, request):
        body = await read_fields(request, optional={"az": NUMBER, "el": NUMBER})
        return web.json_response(await self.controller.goto(**body))

    async def nudge(self, request):
        body = await read_fields(request, {"axis": str, "direction": str})
        await self.controller.nudge(**body)
        return web.json_response({"ok": True})

    async def stop(self, request):
        # The body is not even read: nothing in it may keep the dish from stopping.
        return web.json_response(await to_completion(self.controller.stop()))

    async def lnb(self, request):
        body = await read_fields(request, {"volts": int, "tone": bool})
        await self.controller.set_lnb(**body)
        return web.json_response({"ok": True})

    async def tune(self, request):
        body = await read_fields(request, dict.fromkeys(("mhz", "sr", "std", "pol"), int))
        await self.controller.tune(**body)
        return web.json_response({"ok": True})

    async def raw(self, request):
        body = await read_fields(request, {"text": str})
        return web.json_response({"reply": await self.controller.raw(body["text"])})

    async def unlock(self, request):
        body = await read_fields(request, optional={"seconds": NUMBER})
        await self.controller.unlock(**body)
        return web.json_response(
            {"unlocked_until": self.controller.snapshot()["unlocked_until"]})

    async def lock(self, request):
        self.controller.lock()
        return web.json_response({"ok": True})

    async def ack(self, request):
        self.controller.ack_fault()
        return web.json_response({"ok": True})

    async def emergency_off(self, request):
        await to_completion(self.controller.emergency_off())
        return web.json_response({"ok": True})

    # WebSocket

    async def _snapshots(self):
        async for snapshot in self.controller.subscribe():
            yield "snapshot", snapshot

    @staticmethod
    async def _entries(kind, entries, start):
        async for entry in entries.follow(start):
            yield kind, entry

    async def _scan_updates(self):
        async for update in self.scans.subscribe():
            yield "scan", update

    @staticmethod
    async def _states(kind, source):
        async for state in source.subscribe():
            yield kind, state

    async def _imu_updates(self):
        async for state in self.imu.updates():
            yield "imu", state

    @staticmethod
    def _wants_imu(text):
        """What a client asks for with {"type": "subscribe", "imu": true}, None for others."""
        try:
            message = json.loads(text)
        except (ValueError, TypeError, RecursionError):
            return None
        if isinstance(message, dict) and message.get("type") == "subscribe" \
                and isinstance(message.get("imu"), bool):
            return message["imu"]
        return None

    def _feeds(self, logs):
        """What a socket sends after `logs`: async iterators of (type, data)."""
        def next_after(entries):
            return entries[-1]["seq"] + 1 if entries else 0
        feeds = [self._scan_updates()] if self.scans else []
        feeds += [self._states(kind, source) for kind, source in
                  (("tv", self.satlock), ("track", self.tracker)) if source]
        return feeds + [
            self._snapshots(),
            self._entries("event", self.controller.events, next_after(logs["events"])),
            self._entries("console", self.controller.console, next_after(logs["console"])),
        ]

    async def socket(self, request):
        origin = request.headers.get("Origin")
        if origin is not None and urlsplit(origin).netloc.lower() != request.host.lower():
            raise ApiError(403, "origin", "connections from other sites are refused")
        # The small buffer makes a slow client wait, and so skip to the latest snapshot.
        ws = web.WebSocketResponse(timeout=2, heartbeat=20, compress=False,
                                   max_msg_size=1024, writer_limit=4096)
        await ws.prepare(request)
        self._sockets.add(ws)

        async def send(feed):
            async for kind, data in feed:
                await ws.send_json({"type": kind, "data": data})

        tasks, imu = [], None
        try:
            logs = self._logs()
            await ws.send_json({"type": "log", "data": logs})
            tasks = [asyncio.create_task(send(feed)) for feed in self._feeds(logs)]
            async for message in ws:  # this also notices the end
                wanted = self._wants_imu(message.data) if self.imu else None
                if wanted and imu is None:
                    imu = asyncio.create_task(send(self._imu_updates()))
                    tasks.append(imu)
                elif wanted is False and imu:
                    tasks.remove(imu)
                    imu.cancel()
                    await asyncio.gather(imu, return_exceptions=True)
                    imu = None
        except ConnectionError:
            pass
        finally:
            self._sockets.discard(ws)
            for task in tasks:
                task.cancel()
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception) and not isinstance(result, ConnectionError):
                    log.error("a WebSocket feed failed", exc_info=result)
        return ws

    async def close_sockets(self, app=None):
        closing = [ws.close(code=WSCloseCode.GOING_AWAY) for ws in self._sockets]
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(3):
                await asyncio.gather(*closing, return_exceptions=True)


def create_app(controller, config_store, scans=None, satscans=None, satlock=None,
               tracker=None, imu_view=None):
    """The application. It passes changes of the configuration on to the controller.

    Every route needs the token, also those added later, see Api._is_public.
    """
    api = Api(controller, config_store, scans, satlock, tracker, imu_view)
    config_store.listeners.insert(0, controller.configure)
    app = web.Application(middlewares=[api.middleware], client_max_size=MAX_BODY)
    app.on_response_prepare.append(api.add_headers)
    app.on_shutdown.append(api.close_sockets)
    app.add_routes(api.routes())
    if scans:
        from .scan_api import add_scan_routes  # which imports this module
        add_scan_routes(app, scans, satscans)
    if satlock:
        from .lock_api import add_lock_routes
        add_lock_routes(app, satlock)
    if tracker:
        from .track_api import add_track_routes
        add_track_routes(app, tracker)
    if imu_view:
        from .imu_api import add_imu_routes
        add_imu_routes(app, imu_view)
    if WEB.is_dir():
        app.add_routes([web.get("/", api.index), web.static("/", WEB)])
    return app
