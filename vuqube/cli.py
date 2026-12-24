"""The command line: the service itself, and a client of its HTTP API.

The client uses only the standard library, because importing aiohttp takes seconds on
a Pi Zero.
"""
import argparse
import contextlib
import http.client
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REFUSED, UNREACHABLE = 1, 2  # exit codes
DATA_DIR = "/var/lib/vuqube"
TEMPORARY_TOKEN = "temporary-token"  # in the data directory
URL = "http://127.0.0.1:8080"
TOKEN_FILE = Path("~/.config/vuqube/token")
WATCH_PERIOD, WATCH_RETRIES = 2, 15  # s, failures in a row
TIMEOUT = 75  # s; a blind scan step blocks the dish for 30 s

log = logging.getLogger("vuqube")


class Failure(Exception):
    def __init__(self, message, exit_code=REFUSED, reply=None):
        super().__init__(message)
        self.exit_code = exit_code
        self.reply = reply or {"error": "unreachable" if exit_code == UNREACHABLE
                               else "refused", "message": message}


# The service

def prepare_config(path, data_dir):
    """The Config for the service, always with a token. Tokens are never logged."""
    import secrets

    from .config import Config, ConfigError
    config = Config.load(path)
    if config.load_error:
        log.warning("%s", config.load_error)
    temporary = data_dir / TEMPORARY_TOKEN
    temporary.unlink(missing_ok=True)
    if config.get("access.token"):
        return config
    token = secrets.token_urlsafe(24)
    config = config.update({"access.token": token})
    try:
        config.save(path)
        log.info("created an access token in %s; show it with: sudo vuqube token", path)
    except (ConfigError, OSError) as error:
        log.warning("the configuration cannot be saved: %s", error)
        with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(token + "\n")
        log.warning("created an access token that is valid until the next start, in %s; "
                    "show it with: sudo vuqube token", temporary)
    return config


async def serve(config, config_path, data_dir, sim=False, port=None):
    """Assemble the service and run it until SIGTERM or SIGINT."""
    import asyncio
    import signal

    from aiohttp import web

    from .api import ConfigStore, create_app
    from .controller import Controller
    from .driver import Dish
    from .imu_api import ImuView
    from .mqtt import MqttClient
    from .orientation import Orientation
    from .satlock import SatLock
    from .satscan import SatScan
    from .scan import ScanEngine
    from .tracking import Tracker

    if sim:
        from .simulator import SimTransport
        from .imu_sim import SimulatedImu
        transport = SimTransport()
        imu = SimulatedImu(config, dish=transport)
    else:
        from .imu import Imu
        from .transport import SerialTransport
        imu = Imu(config)
        transport = SerialTransport(config.get("serial.port"),
                                    reconnect_s=config.get("serial.reconnect_s"))

    mqtt = None

    async def power_off():
        await mqtt.power_off()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stop.set)

    store = ConfigStore(config, config_path)
    controller = Controller(Dish(transport), config, data_dir, power_switch=power_off)
    scans = ScanEngine(controller, data_dir)
    orientation = controller.orientation = Orientation(
        controller, imu, path=data_dir / "orientation.json")
    satscans = SatScan(controller, scans, data_dir, orientation)
    satlock = SatLock(controller, scans, satscans, data_dir)
    tracker = Tracker(controller, data_dir, orientation=orientation)
    mqtt = MqttClient(controller, config, scans, apply_config=store.apply)
    # The first listener of the store.
    app = create_app(controller, store, scans, satscans, satlock, tracker,
                     ImuView(controller, orientation, data_dir, satlock, tracker))
    store.listeners.append(imu.configure)
    store.listeners.append(mqtt.configure)

    # Closed in reverse order: the controller last, as it holds what still moves.
    async with contextlib.AsyncExitStack() as stack:
        stack.push_async_callback(controller.close)
        await controller.start()
        stack.push_async_callback(imu.close)
        await imu.start()
        stack.push_async_callback(orientation.close)
        await orientation.start()
        stack.push_async_callback(scans.close)
        await scans.start()
        stack.push_async_callback(satlock.close)
        await satlock.start()
        stack.push_async_callback(tracker.close)
        stack.push_async_callback(mqtt.close)
        await mqtt.start()
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=3)
        stack.push_async_callback(runner.cleanup)
        await runner.setup()
        host, port = config.get("access.host"), port or config.get("access.port")
        try:
            await web.TCPSite(runner, host, port).start()
        except OSError as error:
            raise Failure(f"cannot listen on {host} port {port}: {error.strerror}") from error
        log.info("listening on %s port %s%s", host, port, " (simulated dish)" if sim else "")
        await stop.wait()
        log.info("shutting down")


def _paths(args):
    data = Path(args.data or (Path.home() / ".local/state/vuqube-sim" if args.sim
                              else DATA_DIR))
    return data, args.config or os.fspath(data / "config.json")


def run_serve(args):
    import asyncio
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    data, path = _paths(args)
    if args.sim:
        data.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not data.is_dir():
        raise Failure(f"the data directory {data} does not exist")
    try:
        config = prepare_config(path, data)
    except OSError as error:
        raise Failure(f"no access token could be stored: {error}") from error
    asyncio.run(serve(config, path, data, args.sim, args.port))


def run_token(args):
    """Only reads: run as root, it must leave no files that the service cannot use."""
    data, path = _paths(args)
    try:
        temporary = data / TEMPORARY_TOKEN
        if temporary.exists():
            token = temporary.read_text().strip()
        else:
            token = json.loads(Path(path).read_text())["access"]["token"]
    except PermissionError:
        raise Failure("not permitted; run it with sudo on the machine of the service") from None
    except (OSError, ValueError, KeyError, TypeError):
        token = None
    if not token:
        raise Failure(f"there is no access token in {data} yet; it is made when the service "
                      "starts")
    return {"token": token}, token


# The client

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would take the token to another address."""

    def redirect_request(self, *_):
        return None


def _token():
    token = os.environ.get("VUQUBE_TOKEN")
    if not token:
        path = TOKEN_FILE.expanduser()
        try:
            token = path.read_text().strip()
        except (OSError, ValueError):
            raise Failure(f"no access token: set VUQUBE_TOKEN or put it in {path}") from None
    if not token.isascii() or not token.isprintable():
        raise Failure("the access token contains characters that cannot be sent")
    return token


def call(url, method, path, body=None):
    """The JSON answer of the service; Failure for anything but success."""
    try:
        return json.loads(fetch(url, method, path, body))
    except ValueError as error:
        raise Failure(f"no usable answer from {url}: {error}") from None


def fetch(url, method, path, body=None):
    """The answer of the service as bytes."""
    try:
        request = urllib.request.Request(
            url.rstrip("/") + "/api/" + path, method=method,
            data=None if method == "GET" else json.dumps(body or {}).encode(),
            headers={"Authorization": f"Bearer {_token()}",
                     "Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        with opener.open(request, timeout=TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        try:
            reply = json.load(error)
            message = reply["message"]
        except (ValueError, KeyError, TypeError, OSError):
            raise Failure(f"{url} answered with status {error.code}") from None
        raise Failure(message, UNREACHABLE if error.code == 503 else REFUSED,
                      reply) from None
    except (OSError, http.client.HTTPException) as error:
        reason = getattr(error, "reason", error)
        raise Failure(f"cannot reach the service at {url}: {reason}", UNREACHABLE) from None
    except ValueError as error:
        raise Failure(f"{url} is not a usable address: {error}") from None


def _show(value, digits=None):
    if not value["available"] or value["value"] is None:
        return "unavailable"
    number = value["value"] if digits is None else f"{value['value']:.{digits}f}"
    return f"{number} {value['unit']}".strip()


def format_status(s):
    lines = [f"State       {s['state']}, link {s['link']}",
             f"Azimuth     {_show(s['az'], 1)} (compass {_show(s['compass_az'], 1)})",
             f"Elevation   {_show(s['el'], 1)}",
             f"RF level    {_show(s['rf'])}",
             f"LNB         {_show(s['lnb_volts'])}"
             + (", tone on" if s["lnb_tone"]["value"] else "")]
    targets = [f"{axis} {deg:g} deg" for axis, deg in s["targets"].items() if deg is not None]
    if targets:
        lines.append("Target      " + ", ".join(targets))
    if s["owner"]:
        lines.append(f"In use by   {s['owner']}")
    for name in ("fault", "notice"):
        if s[name]:
            lines.append(f"{name.upper():12}{s[name]['message']}")
    for entry in s.get("off_target", {}).values():
        lines.append(f"Off target  {entry['message']}")
    for axis, entry in s["unstopped"].items():
        lines.append(f"CUT THE POWER: {axis} may not have been stopped: {entry['reason']}")
    return "\n".join(lines + [f"Warning     {text}" for text in s["config_warnings"]])


def _status(args):
    reply = call(args.url, "GET", "status")
    return reply, format_status(reply)


def _goto(args):
    body = {name: value for name in ("az", "el")
            if (value := getattr(args, name)) is not None}
    reply = call(args.url, "POST", "goto", body)
    return reply, "moving to " + ", ".join(f"{k} {v} deg" for k, v in reply.items())


def _nudge(args):
    axis = "az" if args.direction in ("cw", "ccw") else "el"
    body = {"axis": axis, "direction": args.direction}
    return call(args.url, "POST", "nudge", body), "ok"


def _stop(args):
    reply = call(args.url, "POST", "stop")
    return reply, reply["message"]


def _lnb(args):
    return call(args.url, "POST", "lnb", {"volts": args.volts, "tone": args.tone}), "ok"


def _tune(args):
    body = {name: getattr(args, name) for name in ("mhz", "sr", "std", "pol")}
    return call(args.url, "POST", "tune", body), "ok; the dish does not report a lock"


def _raw(args):
    reply = call(args.url, "POST", "raw", {"text": " ".join(args.text)})
    return reply, reply["reply"]


def _simple(args):
    return call(args.url, "POST", args.command), "ok"


def _config(args):
    if args.words[:1] == ["set"]:
        return _config_set(args.url, args.words[1:])
    if len(args.words) > 1:
        raise Failure("to change values: vuqube config set KEY=VALUE ...")
    config = call(args.url, "GET", "config")["config"]
    if not args.words:
        return config, "\n".join(f"{key} = {json.dumps(value)}"
                                 for key, value in config.items())
    key = args.words[0]
    if key not in config:
        raise Failure(f"{key}: unknown key")
    return {key: config[key]}, json.dumps(config[key])


def _config_set(url, words):
    """Everything goes into one request, as some values are only accepted together."""
    if not words or not all("=" in word for word in words):
        raise Failure("config set takes KEY=VALUE, once or more")
    schema, changes = call(url, "GET", "schema"), {}
    for word in words:
        key, _, text = word.partition("=")
        spec = schema.get(key, {})
        if text == "-":
            text = _ask(key)
        elif text and spec.get("secret"):
            raise Failure(f"{key} is a secret and would stay in the history of the shell: "
                          f"write {key}=- to be asked for it")
        changes[key] = text
        if spec.get("type") != "str":
            # What is not JSON is sent as it is, and the service says what is wrong with it.
            with contextlib.suppress(ValueError):
                changes[key] = json.loads(text)
    reply = call(url, "PATCH", "config", changes)
    waiting = [key for key in changes if key in reply["restart_required"]]
    return reply, "saved" + ("; takes effect after a restart of the service: "
                             + ", ".join(waiting) if waiting else "")


def _ask(key):
    """A value from a prompt that does not show it, or a line of a redirected input."""
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(f"{key}: ")
    line = sys.stdin.readline()
    if not line:
        raise Failure(f"no value for {key} on the standard input")
    return line.rstrip("\r\n")


# Scans

def _note(text):
    """For people, beside the answer on the standard output."""
    print(text, file=sys.stderr, flush=True)


def _duration(seconds):
    if seconds is None:
        return "unknown"
    minutes = round(seconds / 60)
    if minutes < 2:
        return f"{round(seconds)} s"
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60} min"


def _scan_path(id, action=""):
    return f"scans/{urllib.parse.quote(id, safe='')}{action}"


def _region(spec):
    return (f"azimuth {spec['az_min']} to {spec['az_max']}, "
            f"elevation {spec['el_min']} to {spec['el_max']} deg")


def _format_scan(scan):
    text = (f"{scan['id']}  {scan['state']:9}  {scan['spec']['mode']:7}  "
            f"{_region(scan['spec'])}, {scan['rows_done']}/{scan['rows']} rows")
    return text + (f"  ({scan['message']})" if scan["message"] else "")


def _format_progress(progress):
    if not progress:
        return "no scan yet"
    text = (f"{progress['id']}  {progress['state']}, {progress['percent']:g} %, "
            f"row {progress['row']}/{progress['rows']}")
    if progress["state"] in ("running", "paused"):
        text += f", {_duration(progress['eta_s'])} left"
    return text + (f"  ({progress['message']})" if progress["message"] else "")


def _watch(url, id):
    """Show the progress of a scan until it no longer runs."""
    failures = 0
    while True:
        try:
            progress = call(url, "GET", "scans")["progress"]
            failures = 0
        except Failure as failure:  # a long scan outlives short interruptions
            failures += 1
            if failure.exit_code != UNREACHABLE or failures > WATCH_RETRIES:
                raise
            _note(str(failure))
        else:
            if not progress or progress["id"] != id:  # another one has been started since
                scan = call(url, "GET", _scan_path(id))
                state, reply, text = scan["state"], scan, _format_scan(scan)
            else:
                state, reply, text = progress["state"], progress, _format_progress(progress)
            if state == "done":
                return reply, text
            if state != "running":
                raise Failure(text, reply=reply)
            _note(text)
        try:
            time.sleep(WATCH_PERIOD)
        except KeyboardInterrupt:
            _note("no longer watching; the scan goes on")
            raise


def _started(args, scan):
    if args.watch:
        _note(f"scan {scan['id']} is running")
        return _watch(args.url, scan["id"])
    return scan, f"scan {scan['id']} is running"


def _show_estimate(url, spec):
    found = call(url, "POST", "scans/estimate", spec)
    _note(f"{found['spec']['mode']} scan, {_region(found['spec'])}, "
          f"{found['rows']} rows: about {_duration(found['seconds'])}")
    return found["spec"]


def _scan_start(args):
    spec = {name: value for name in ("mode", "el_step", "az_step", "settle_s", "samples")
            if (value := getattr(args, name)) is not None}
    for axis in ("az", "el"):
        if getattr(args, axis):
            spec[f"{axis}_min"], spec[f"{axis}_max"] = getattr(args, axis)
    spec = _show_estimate(args.url, spec)
    return _started(args, call(args.url, "POST", "scans", spec))


def _scan_status(args):
    progress = call(args.url, "GET", "scans")["progress"]
    if args.watch and progress and progress["state"] == "running":
        return _watch(args.url, progress["id"])
    return progress, _format_progress(progress)


def _scan_list(args):
    scans = call(args.url, "GET", "scans")["scans"]
    return scans, "\n".join(map(_format_scan, scans)) or "no scans"


def _scan_end(args):
    """Pause or cancel the current scan."""
    progress = call(args.url, "GET", "scans")["progress"]
    if not progress:
        raise Failure("there is no scan")
    scan = call(args.url, "POST", _scan_path(progress["id"], f"/{args.action}"))
    return scan, _format_scan(scan)


def _scan_resume(args):
    return _started(args, call(args.url, "POST", _scan_path(args.id, "/resume")))


def _scan_delete(args):
    return call(args.url, "DELETE", _scan_path(args.id)), "deleted"


def _scan_export(args):
    data = fetch(args.url, "GET", _scan_path(args.id, "/points.csv"))
    if args.output is None:
        sys.stdout.write(data.decode())
        return None
    try:
        Path(args.output).write_bytes(data)
    except OSError as error:
        raise Failure(f"{args.output}: {error.strerror}") from None
    return {"file": args.output, "bytes": len(data)}, f"{args.output}: {len(data)} bytes"


def _satscan_plan(args):
    plan = call(args.url, "GET", "satscan")
    lines = ["aligned" if plan["aligned"] else "not aligned"]
    lines += [text for text in (plan["problem"], plan["satellites_problem"]) if text]
    if plan["region"]:
        lines.append(f"region: {_region(plan['region'])}")
    for satellite in plan["satellites"]:
        place = f"compass {satellite['compass_az']:.1f}, elevation {satellite['el']:.1f}"
        if satellite["dish_az"] is not None:
            place += f"; dish {satellite['dish_az']:.1f} / {satellite['dish_el']:.1f}"
        if satellite["within_reach"] is False:
            place += "; out of reach"
        lines.append(f"{satellite['name']} ({satellite['longitude']:g}): {place}")
    return plan, "\n".join(lines)


def _satscan_start(args):
    plan = call(args.url, "GET", "satscan")
    if not plan["region"]:
        raise Failure(plan["problem"])
    if plan["problem"]:
        _note(plan["problem"])
    _show_estimate(args.url, plan["region"])
    return _started(args, call(args.url, "POST", "satscan"))


def _satscan_path(id, action=""):
    return f"satscan/{urllib.parse.quote(id, safe='')}{action}"


def _satscan_show(args):
    found = call(args.url, "GET", _satscan_path(args.id))
    lines = [f"{len(found['peaks'])} peaks"]
    lines += [text for text in (found["problem"], found["satellites_problem"]) if text]
    for peak in found["peaks"]:
        names = ", ".join(f"{c['name']} ({c['distance_deg']:.1f} deg away)"
                          for c in peak["candidates"])
        lines.append(f"peak {peak['index']}: az {peak['az']:.1f}, el {peak['el']:.1f}, "
                     f"level {peak['level']}, snr {peak['snr']:g}"
                     + (f"; candidates: {names}" if names else ""))
    return found, "\n".join(lines + [f"channels: {found['channels']}"])


def _satscan_align(args):
    found = call(args.url, "POST", _satscan_path(args.id, "/align"),
                 {"peak": args.peak, "longitude": args.longitude})
    text = (f"heading offset {found['heading_offset']:.2f} deg, elevation "
            f"correction {found['el_offset']:.2f} deg")
    if args.save:
        call(args.url, "PATCH", "config", found["changes"])
    return found | {"saved": args.save}, \
        text + ("; saved" if args.save else "; not saved, add --save to use it")


# TV satellites and tracking

def _angles(place):
    if not place:
        return "unknown"
    text = f"compass {place['compass_az']:.1f}, elevation {place['el']:.1f}"
    if place["dish_az"] is not None:
        text += f"; dish {place['dish_az']:.1f} / {place['dish_el']:.1f}"
    return text


def _tv_list(args):
    found = call(args.url, "GET", "tv")
    lines = [(found["problem"] or "TV satellites")]
    for satellite in found["satellites"]:
        lines.append(f"{satellite['name']} ({satellite['longitude']:g}): {_angles(satellite)}"
                     + ("; out of reach" if satellite["within_reach"] is False else ""))
    if found["list_problem"]:
        lines.append(found["list_problem"])
    return found, "\n".join(lines)


def _tv_lock(args):
    body = {"longitude": args.longitude}
    if args.volts is not None:
        body["volts"] = args.volts
    if args.tone is not None:
        body["tone"] = args.tone
    answer = call(args.url, "POST", "tv/lock", body)
    return answer, "\n".join([*_setup(answer.get("setup")), "looking for the satellite; see vuqube tv status"])


def _setup(setup):
    return [setup["text"], "the receiver does not confirm reception"] if setup else []


def _tv_status(args):
    state = call(args.url, "GET", "tv/state")
    lines = [f"{state['state'].replace('_', ' ')}"]
    if state["satellite"]:
        lines[0] += f": {state['satellite']['name']} ({state['satellite']['longitude']:g})"
    if state["message"]:
        lines.append(state["message"])
    lines += _setup(state["setup"])
    if state["peak"]:
        lines.append(f"peak at az {state['peak']['az']:.1f}, el {state['peak']['el']:.1f}")
    if state["rf"] is not None:
        lines.append(f"RF level {state['rf']}, background {state['background']}")
    if state["others"]:
        lines.append("also within the beam: " + ", ".join(state["others"]))
    return state, "\n".join(lines)


def _tv_cancel(args):
    return call(args.url, "POST", "tv/cancel"), "ok"


def _clock(ts, form="%d %b %H:%M:%S"):
    return time.strftime(form, time.localtime(ts))


def _track_search(args):
    found = call(args.url, "GET", "track/search?" + urllib.parse.urlencode(
        {"q": " ".join(args.text)}))
    lines = [f"{s['id']:>9}  {s['name']}  (data of {s['epoch'][:16]} UTC)"
             for s in found["results"]] or ["nothing found"]
    return found, "\n".join(lines + [found["message"]] * bool(found["message"]))


def _track_passes(args):
    found = call(args.url, "GET", f"track/passes/{args.id}?hours={args.hours}")
    lines = [f"{found['satellite']['name']}, now {_angles(found['now'])}"]
    lines += [text for text in (found["problem"], found["message"]) if text]
    for entry in found["passes"]:
        reach = ", ".join(f"{_clock(a, '%H:%M:%S')}-{_clock(b, '%H:%M:%S')}"
                          for a, b in entry["reachable"])
        lines.append(f"{_clock(entry['start'])} to {_clock(entry['end'])}, up to "
                     f"{entry['max_el']:.0f} deg; within reach: {reach or 'never'}")
    if not found["passes"] and not found["problem"]:
        lines.append("no passes")
    return found, "\n".join(lines)


def _track_start(args):
    return call(args.url, "POST", "track/start", {"id": args.id}), \
        "started; see vuqube track status"


def _track_status(args):
    state = call(args.url, "GET", "track/state")
    lines = [f"{state['state'].replace('_', ' ')}"]
    if state["satellite"]:
        lines[0] += f": {state['satellite']['name']} ({state['satellite']['id']})"
    if state["message"]:
        lines.append(state["message"])
    if state["now"]:
        lines.append(f"satellite at {_angles(state['now'])}, {state['now']['range_km']} km")
    if state["target"]:
        lines.append(f"dish sent to {state['target']['az']} / {state['target']['el']}"
                     + (f", off by {state['error_deg']:.1f} deg"
                        if state["error_deg"] is not None else ""))
    for key, label in (("next_start", "within reach from"), ("ends", "until")):
        if state[key]:
            lines.append(f"{label} {_clock(state[key])}")
    return state, "\n".join(lines)


def _track_stop(args):
    return call(args.url, "POST", "track/stop"), "ok"


# The motion sensor

def _number(value, unit=" deg", digits=1):
    return "unknown" if value is None else f"{value:.{digits}f}{unit}"


def _format_imu(state):
    info, sample, fix = state["info"], state["readings"], state["gnss"]
    found, looks, run = state["orientation"], state["boresight"], state["run"]
    lines = [f"Sensor      {info['model'] or 'none'}, link {info['link']}"
             + (f", {info['port']}" if info["port"] else "")
             + (f": {info['error']}" if info["error"] else "")]
    if sample:
        lines.append(f"Readings    heading {_number(sample['heading'])} (magnetic), pitch "
                     f"{_number(sample['pitch'])}, roll {_number(sample['roll'])}")
    if fix:
        lines.append(f"GNSS        fix {fix['fix']}, {fix['sats'] or 0} satellites")
    site = state["site"]
    lines.append(f"Site        {_number(site['lat'], '', 5)}, {_number(site['lon'], '', 5)} "
                 f"({site['source']})")
    lines.append(f"Dish looks  compass {_number(looks['heading'])}, elevation "
                 f"{_number(looks['el'])}")
    text = f"Direction   from {found['source']}"
    if found["quality"]:
        text += f", {found['quality']}, accurate to about {_number(found['accuracy'])}"
    if found["heading_offset"] is not None:
        text += (f"; heading offset {found['heading_offset']:.1f}, elevation correction "
                 f"{found['el_offset']:.2f} deg")
    lines.append(text)
    if found["tilt"] is not None:
        lines.append(f"Tilt        {found['tilt']:.1f} deg towards compass "
                     f"{found['tilt_az']:.0f}")
    if made := state["calibration"]:
        lines.append(f"Calibration compass error {made['before']:.1f} deg before, "
                     f"{made['after']:.1f} after")
    if found["refinement"]:
        better = found["refinement"]
        lines.append(f"Refinement  {better['name']} suggests a heading offset of "
                     f"{better['heading_offset']:.1f} deg: vuqube imu refine")
    if found["problem"]:
        lines.append(f"Note        {found['problem']}")
    if run["state"] != "idle":
        lines.append(f"Run         {run['state']}: {run['message']}")
    return "\n".join(lines)


def _imu(args):
    if args.action in ("cancel", "refine"):
        return call(args.url, "POST", f"imu/{args.action}"), "ok"
    if args.action == "calibrate":
        call(args.url, "POST", "imu/calibration" if args.full else "imu/calibrate")
        shown = None
        while True:
            state = call(args.url, "GET", "imu")
            run = state["run"]
            if run["state"] != "running":
                break
            if run["message"] != shown:
                shown = run["message"]
                _note(shown)
            try:
                time.sleep(1)
            except KeyboardInterrupt:
                _note("no longer watching; the run goes on, vuqube stop ends it")
                raise
        if run["state"] == "failed":
            raise Failure(f"the orientation run failed: {run['message']}")
    else:
        state = call(args.url, "GET", "imu")
    return state, _format_imu(state)


def _place(args):
    query = "" if args.longitude is None else f"?longitude={args.longitude}"
    found = call(args.url, "GET", "imu/placing" + query)
    lines = [found["message"]]
    if found["dead_zone"]:
        lines.append("Dead zone from compass {from:.0f} clockwise to {to:.0f}".format(
            **found["dead_zone"]))
    if level := found["level"]:
        lines.append(f"Tilt {level['tilt']:.1f} deg towards compass {level['direction']:.0f}"
                     + (", measured across the beam only" if level["partial"] else ""))
    reasons = {None: "within reach", "elevation": "too low or too high",
               "dead_zone": "in the dead zone"}
    lines += [f"{s['name']} ({s['longitude']:g}): compass {s['compass_az']:.1f}, elevation "
              f"{s['el']:.1f}; {reasons[s['reason']]}" for s in found["satellites"]]
    return found, "\n".join(lines)


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse would exit with 2, which means unreachable
        self.print_usage(sys.stderr)
        self.exit(REFUSED, f"{self.prog}: {message}\n")


def _parser():
    # Accepted before and after the command; the latter must not reset the former.
    shared = _Parser(add_help=False, argument_default=argparse.SUPPRESS)
    shared.add_argument("--json", action="store_true", help="print the answer as JSON")
    shared.add_argument("--url", help=f"address of the service (VUQUBE_URL, {URL})")
    parser = _Parser(prog="vuqube", parents=[shared],
                     description="Remote control for the VuQube satellite dish",
                     epilog="Exit codes: 0 done, 1 refused, 2 service or dish not reachable.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, run, text):
        command = commands.add_parser(name, help=text, description=text, parents=[shared])
        command.set_defaults(run=run)
        return command

    for name, run, text in (("serve", run_serve, "run the service"),
                            ("token", run_token, "show the access token of this machine")):
        command = add(name, run, text)
        command.add_argument("--data", help=f"data directory ({DATA_DIR})")
        command.add_argument("--config", help="configuration file (config.json in it)")
        command.add_argument("--sim", action="store_true", help="use a simulated dish")
        if name == "serve":
            command.add_argument("--port", type=int, help="listen here, not on access.port")
    add("status", _status, "show the state of the dish")
    goto = add("goto", _goto, "move to dish angles in degrees")
    goto.add_argument("--az", type=float)
    goto.add_argument("--el", type=float)
    add("nudge", _nudge, "one small, inexact step").add_argument(
        "direction", choices=("cw", "ccw", "up", "down"))
    add("stop", _stop, "stop all motion and any scan")
    lnb = add("lnb", _lnb, "set the LNB supply")
    lnb.add_argument("volts", type=int, choices=(0, 13, 14, 18))
    lnb.add_argument("--tone", action="store_true", help="22 kHz tone")
    tune = add("tune", _tune, "tune the receiver")
    tune.add_argument("mhz", type=int)
    tune.add_argument("sr", type=int, help="symbol rate in kbit/s")
    tune.add_argument("std", type=int, help="2 DVB-S, 3 DVB-S2, 6 DSS")
    tune.add_argument("pol", type=int, help="0 18 V, 1 13 V, 2 18 V + tone, 3 13 V + tone")
    config = add("config", _config, "show the configuration, or one key, or change it")
    config.add_argument("words", nargs="*", metavar="KEY | set KEY=VALUE ...",
                        help="KEY=- asks for the value, or reads it from the standard input")

    def group(name, text):
        actions = commands.add_parser(name, help=text, description=text).add_subparsers(
            dest="action", required=True, metavar="action")

        def add_action(name, run, text, id=False, watch=False):
            action = actions.add_parser(name, help=text, description=text, parents=[shared])
            action.set_defaults(run=run)
            if id:
                action.add_argument("id", help="as shown by scan list")
            if watch:
                action.add_argument("--watch", action="store_true",
                                    help="show the progress until the scan ends")
            return action
        return add_action

    scan = group("scan", "scan the sky and handle stored scans")
    start = scan("start", _scan_start, "start a scan; what is not given comes from the "
                 "configuration, by default the full reachable sky", watch=True)
    start.add_argument("--mode", choices=("fast", "precise"))
    for axis in ("az", "el"):
        start.add_argument(f"--{axis}", type=int, nargs=2, metavar=("MIN", "MAX"))
    start.add_argument("--el-step", type=int, help="deg")
    start.add_argument("--az-step", type=int, help="deg, precise mode")
    start.add_argument("--settle", dest="settle_s", type=float, help="s, precise mode")
    start.add_argument("--samples", type=int, help="per point, precise mode")
    scan("status", _scan_status, "show the current scan, or the last one", watch=True)
    scan("list", _scan_list, "list all scans")
    scan("pause", _scan_end, "pause the current scan")
    scan("resume", _scan_resume, "continue a paused scan", id=True, watch=True)
    scan("cancel", _scan_end, "end the current scan")
    scan("delete", _scan_delete, "delete a scan and its data", id=True)
    scan("export", _scan_export, "write the points of a scan as CSV", id=True).add_argument(
        "-o", "--output", metavar="FILE", help="instead of the standard output")
    satscan = group("satscan", "find satellites")
    satscan("plan", _satscan_plan, "show the arc and the region to scan")
    satscan("start", _satscan_start, "scan that region", watch=True)
    satscan("show", _satscan_show, "show the peaks of a scan", id=True)
    align = satscan("align", _satscan_align, "work out the alignment from a peak and its "
                    "satellite", id=True)
    align.add_argument("peak", type=int, help="as shown by satscan show")
    align.add_argument("longitude", type=float, help="of the satellite, east is positive")
    align.add_argument("--save", action="store_true", help="use this alignment from now on")
    tv = group("tv", "point at a TV satellite")
    tv("list", _tv_list, "show the satellites and which are within reach")
    find = tv("lock", _tv_lock, "find a satellite and stay on it")
    find.add_argument("longitude", type=float, help="of the satellite, east is positive")
    find.add_argument("--volts", type=int, choices=(13, 18),
                      help="LNB supply; without it, as the satellite needs")
    find.add_argument("--tone", action=argparse.BooleanOptionalAction,
                      help="22 kHz tone; without it, as the satellite needs")
    tv("status", _tv_status, "show the state")
    tv("cancel", _tv_cancel, "end the search or the lock")
    track = group("track", "follow a satellite with CelesTrak data")
    track("search", _track_search, "search by name or catalogue number").add_argument(
        "text", nargs="+")
    ahead = track("passes", _track_passes, "show when a satellite can be followed")
    ahead.add_argument("id", type=int, help="catalogue number, 25544 for the ISS")
    ahead.add_argument("--hours", type=int, default=24)
    track("start", _track_start, "follow a satellite through its next pass").add_argument(
        "id", type=int, help="catalogue number")
    track("status", _track_status, "show the state")
    track("stop", _track_stop, "end tracking")
    imu = add("imu", _imu, "show the motion sensor and the direction of the dish")
    imu.add_argument("action", nargs="?", choices=("calibrate", "cancel", "refine"),
                     help="calibrate: turn the dish round and work out how the unit stands; "
                     "cancel: end that; refine: take over what a locked satellite suggests")
    imu.add_argument("--full", action="store_true",
                     help="with calibrate: at three elevations, which also calibrates the "
                     "compass; takes about three minutes")
    add("place", _place, "how to turn the unit so that its dead zone is out of the way"
        ).add_argument("longitude", type=float, nargs="?",
                       help="of a satellite, east is positive; without it, for all")
    add("raw", _raw, "send a line to the console of the dish").add_argument(
        "text", nargs="+")
    add("unlock", _simple, "allow service commands for a while")
    add("lock", _simple, "end the unlock")
    add("ack", _simple, "acknowledge a fault")
    add("emergency-off", _simple, "cut the power of the dish, if a switch is configured")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    args.url = getattr(args, "url", None) or os.environ.get("VUQUBE_URL") or URL
    as_json = getattr(args, "json", False)
    try:
        result = args.run(args)
        if result:
            reply, text = result
            print(json.dumps(reply) if as_json else text)
    except Failure as failure:
        if as_json:
            print(json.dumps(failure.reply))
        else:
            print(f"vuqube: {failure}", file=sys.stderr)
        return failure.exit_code
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
