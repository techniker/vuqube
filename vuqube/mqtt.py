"""Commands and state over an MQTT broker.

paho runs its network loop in its own thread. That thread only hands what it receives
to the event loop; everything else here, and every call of the controller, runs on the
loop. Payloads are never logged, since those of the config command can hold anything.
"""
import asyncio
import contextlib
import json
import logging
import re

from paho.mqtt import client as paho

from .config import SCHEMA, ConfigError
from .errors import ControllerError, PowerSwitchFailed
from .protocol import ProtocolError
from .transport import CommandTimeout, LinkDown

log = logging.getLogger(__name__)

PUBLISH_S = 0.5  # state topics are published at most this often
CONFIRM_S = 5  # for the broker to confirm the power-off message
MAX_COMMANDS = 4  # in progress at once, stop not counted
MAX_STOPS = 8
MAX_PAYLOAD = 16384

_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_CHANGEABLE = ("limits.", "motion.", "telemetry.", "site.", "orientation.",
               "scan.", "satscan.", "display.")
_SETTINGS = tuple(key for key in SCHEMA if key.startswith("mqtt."))
_SPEC = ("mode", "az_min", "az_max", "el_min", "el_max", "el_step", "az_step", "settle_s",
         "samples")
_STATE = {
    "state/position": ("state", "link", "az", "compass_az", "el", "moving", "targets",
                       "fault", "notice", "off_target", "unstopped"),
    "state/signal": ("rf",),
    "state/lnb": ("lnb_volts", "lnb_tone"),
    "state/receiver": ("tuner", "firmware", "cpld"),
}


class _Refused(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.reply = {"ok": False, "error": code, "message": message, **extra}


def _fields(body, *required, optional=()):
    """The named values of `body`; anything missing or unknown is refused."""
    missing = [name for name in required if name not in body]
    unknown = [name for name in body if name not in (*required, *optional)]
    if missing or unknown:
        problems = [f"missing {name}" for name in missing] + \
                   [f"unknown field {name[:32]}" for name in unknown]
        raise _Refused("invalid", ", ".join(problems))
    return body


def _without_times(value):
    if isinstance(value, dict):
        return {key: _without_times(item) for key, item in value.items() if key != "ts"}
    return value


class MqttClient:
    def __init__(self, controller, config, scans=None, apply_config=None,
                 client_factory=None):
        self._controller = controller
        self._config = config
        self._scans = scans
        self._apply_config = apply_config
        self._factory = client_factory or (
            lambda: paho.Client(paho.CallbackAPIVersion.VERSION2))
        self._client = None
        self._prefix = ""
        self._loop = None
        self._publisher = None
        self._switching = None  # the task that replaces one connection by the next
        self._commands = set()
        self._stops = set()
        self._sent = {}
        self._started = False

    async def start(self):
        """Connect if enabled. Does not wait for the broker."""
        self._loop = asyncio.get_running_loop()
        self._started = True
        self._connect()
        self._publisher = asyncio.create_task(self._publish_loop())

    async def close(self):
        self._started = False
        if self._publisher:
            self._publisher.cancel()
        for task in self._commands:
            task.cancel()
        if self._stops:
            await asyncio.wait(self._stops, timeout=10)
        for task in self._stops:
            task.cancel()
        tasks = [*self._commands, *self._stops, *filter(None, [self._publisher])]
        await asyncio.gather(*tasks, return_exceptions=True)
        self._replace()
        await self._switching

    def configure(self, config):
        """Take over a changed configuration; reconnects if an mqtt.* setting changed.

        Returns something that may be awaited, but need not be.
        """
        changed = any(config.get(key) != self._config.get(key) for key in _SETTINGS)
        self._config = config
        if changed and self._started:
            self._replace()
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        return done

    async def power_off(self):
        """Publish the power-off message and wait until the broker has confirmed it."""
        topic = self._config.get("power.off_topic")
        client = self._client
        if not topic:
            raise PowerSwitchFailed("switching off was not possible: no power-off topic is set")
        # While disconnected paho would keep the message and send it at some later time.
        if client is None or not client.is_connected():
            raise PowerSwitchFailed("switching off was not possible: no MQTT broker connected")
        try:
            sent = client.publish(topic, self._config.get("power.off_payload"), qos=1)
            await asyncio.to_thread(sent.wait_for_publish, CONFIRM_S)
            confirmed = sent.is_published()
        except (RuntimeError, ValueError, OSError):
            confirmed = False
        if not confirmed:
            self._replace()  # drops the message, so that it is not repeated later
            raise PowerSwitchFailed("switching off was not confirmed by the MQTT broker")

    # Connection

    def _replace(self):
        """Retire the present connection, then make a new one if wanted."""
        old, self._client = self._client, None
        previous, prefix = self._switching, self._prefix

        async def replace():
            if previous:
                await previous
            if old:
                await asyncio.to_thread(self._retire, old, prefix)
            if self._started and self._switching is task:
                self._connect()

        task = self._switching = asyncio.create_task(replace())

    def _connect(self):
        config = self._config
        if not config.get("mqtt.enabled"):
            return
        self._prefix = prefix = config.get("mqtt.prefix").rstrip("/")
        try:
            client = self._factory()
            client.on_connect = self._paho_connect
            client.on_message = self._paho_message
            client.will_set(f"{prefix}/status", "offline", qos=1, retain=True)
            client.reconnect_delay_set(1, 60)
            if config.get("mqtt.username"):
                client.username_pw_set(config.get("mqtt.username"),
                                       config.get("mqtt.password") or None)
            if config.get("mqtt.tls"):
                client.tls_set()
            client.connect_async(config.get("mqtt.host"), config.get("mqtt.port"))
            client.loop_start()
        except (OSError, ValueError) as error:
            log.warning("MQTT could not be set up: %s", error)
            return
        self._client = client

    @staticmethod
    def _retire(client, prefix):
        # A clean disconnect suppresses the last will.
        with contextlib.suppress(RuntimeError, ValueError, OSError):
            if client.is_connected():
                client.publish(f"{prefix}/status", "offline", qos=1,
                               retain=True).wait_for_publish(1)
        client.disconnect()
        client.loop_stop()

    # Called on paho's thread

    def _paho_connect(self, client, userdata, flags, reason_code, properties=None):
        self._hand_over(self._connected, client, reason_code)

    def _paho_message(self, client, userdata, message):
        if not message.retain:  # a reconnect must not repeat an old command
            self._hand_over(self._received, client, message.topic, message.payload)

    def _hand_over(self, *call):
        with contextlib.suppress(RuntimeError):  # the loop has been closed
            self._loop.call_soon_threadsafe(*call)

    # Everything below runs on the event loop

    def _connected(self, client, reason_code):
        if client is not self._client:
            return
        if reason_code != 0:
            log.warning("MQTT broker refused the connection: %s", reason_code)
            return
        log.info("connected to the MQTT broker")
        client.subscribe(f"{self._prefix}/cmd/#", qos=1)
        client.publish(f"{self._prefix}/status", "online", qos=1, retain=True)
        self._sent.clear()

    async def _publish_loop(self):
        while True:
            try:
                self._publish_state()
            except Exception:
                log.exception("MQTT state could not be published")
            await asyncio.sleep(PUBLISH_S)

    def _publish_state(self):
        if self._client is None or not self._client.is_connected():
            return
        snapshot = self._controller.snapshot()
        for topic, names in _STATE.items():
            self._send_changed(topic, {name: snapshot.get(name) for name in names})
        progress = self._scans.progress() if self._scans else None
        if progress is not None:
            self._send_changed("scan/progress", progress)
            if progress.get("state") not in (None, "idle", "running", "paused"):
                self._send_changed("scan/result", progress)

    def _send_changed(self, topic, data):
        key = json.dumps(_without_times(data), sort_keys=True)
        if self._sent.get(topic) != key:
            self._sent[topic] = key
            self._client.publish(f"{self._prefix}/{topic}", json.dumps(data), qos=0,
                                 retain=True)

    def _received(self, client, topic, payload):
        head = f"{self._prefix}/cmd/"
        if client is not self._client or not topic.startswith(head):
            return
        name = topic[len(head):]
        body = None
        if len(payload) <= MAX_PAYLOAD:
            with contextlib.suppress(ValueError, RecursionError):
                body = json.loads(payload)
        request = body.pop("id", None) if isinstance(body, dict) else None
        if not (isinstance(request, str) and _ID.fullmatch(request)):
            request = "_"
        if name == "stop":  # whatever the payload, and never refused for being busy
            tasks, limit, body = self._stops, MAX_STOPS, {}
        else:
            tasks, limit = self._commands, MAX_COMMANDS
            if not isinstance(body, dict):
                self._reply(request, _Refused("invalid", "not a JSON object").reply)
                return
        if len(tasks) >= limit:
            self._reply(request, _Refused("busy", "too many commands in progress").reply)
            return
        task = asyncio.create_task(self._run(name, body, request))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def _reply(self, request, reply):
        if self._client is not None:
            self._client.publish(f"{self._prefix}/reply/{request}", json.dumps(reply), qos=1)

    async def _run(self, name, body, request):
        try:
            reply = {"ok": True, **(await self._execute(name, body) or {})}
        except _Refused as error:
            reply = error.reply
        except ConfigError as error:
            reply = _Refused("invalid", str(error), fields=error.errors).reply
        except ControllerError as error:
            reply = _Refused(error.code, str(error)).reply
        except LinkDown as error:
            reply = _Refused("link_down", str(error)).reply
        except CommandTimeout as error:
            reply = _Refused("timeout", str(error)).reply
        except ProtocolError as error:
            reply = _Refused("protocol", str(error)).reply
        except (ValueError, TypeError, KeyError) as error:
            text = "invalid value" if name == "config" else str(error)
            reply = _Refused("invalid", text).reply
        except Exception as error:
            # No traceback: it could quote the payload.
            log.error("MQTT command %s failed: %s", name, type(error).__name__)
            reply = _Refused("internal", "the command failed").reply
        if not reply["ok"]:
            log.info("MQTT command refused: %s", reply["error"])
        self._reply(request, reply)

    async def _execute(self, name, body):
        controller = self._controller
        match name:
            case "goto":
                return await controller.goto(**_fields(body, optional=("az", "el")))
            case "nudge":
                await controller.nudge(**_fields(body, "axis", "direction"))
            case "stop":
                return await controller.stop()
            case "lnb":
                _fields(body, "volts", optional=("tone",))
                await controller.set_lnb(body["volts"], body.get("tone", False))
            case "tune":
                await controller.tune(**_fields(body, "mhz", "sr", "std", "pol"))
            case "config":
                await self._configure_command(_fields(body, "changes")["changes"])
            case "scan/start" | "scan/pause" | "scan/resume" | "scan/cancel":
                return await self._scan(name.removeprefix("scan/"), body)
            case _:
                raise _Refused("unknown_command", "no such command")

    async def _configure_command(self, changes):
        if not isinstance(changes, dict):
            raise _Refused("invalid", "changes must be an object of key and value")
        protected = [key for key in changes
                     if not key.startswith(_CHANGEABLE) or SCHEMA.get(key, {}).get("secret")]
        if protected:
            raise _Refused("forbidden", "cannot be changed over MQTT: " + ", ".join(protected))
        if self._apply_config is None:
            raise _Refused("unavailable", "the configuration cannot be changed here")
        await self._apply_config(changes)

    async def _scan(self, action, body):
        if self._scans is None:
            raise _Refused("unavailable", "scans are not available")
        if action == "start":
            _fields(body, optional=_SPEC)
            from .scan import ScanSpec  # only needed here
            scan = await self._scans.begin(ScanSpec.from_dict(body, self._config))
            return {"scan": scan}
        if action == "resume":
            await self._scans.resume(_fields(body, "scan")["scan"])
        else:
            _fields(body)
            await getattr(self._scans, action)()
