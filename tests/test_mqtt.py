"""The MQTT client against a fake paho client."""
import asyncio
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from vuqube import mqtt
from vuqube.config import Config
from vuqube.errors import OutOfLimits, PowerSwitchFailed

ON = {"mqtt.enabled": True, "mqtt.host": "broker.example",
      "power.off_topic": "socket/set"}


class Paho:
    def __init__(self):
        self.published, self.calls, self.confirm = [], [], True

    def is_connected(self):
        return "disconnect" not in self.calls

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))
        return SimpleNamespace(wait_for_publish=lambda timeout=None: None,
                               is_published=lambda: self.confirm)

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append(
            (name, args) if args else name) or None

    def replies(self):
        return [(topic.rsplit("/", 1)[1], json.loads(payload))
                for topic, payload, *_ in self.published if "/reply/" in topic]


class Controller:
    def __init__(self):
        self.calls = []
        self.release = asyncio.Event()

    def snapshot(self):
        return {"state": "idle", "rf": {"value": 2000, "ts": 1.0}}

    async def goto(self, az=None, el=None):
        self.calls.append("goto")
        if az == 999:
            raise OutOfLimits("azimuth out of limits")
        if az == 100:
            await self.release.wait()
        return {"az": az}

    async def stop(self):
        self.calls.append("stop")
        return {"held": {}, "unconfirmed": {}, "message": "nothing was moving"}


def run(scenario, **options):
    async def main():
        clients = []
        controller = Controller()
        client = mqtt.MqttClient(
            controller, Config().update(ON),
            client_factory=lambda: clients.append(Paho()) or clients[-1], **options)
        await client.start()

        async def send(name, payload, retain=False):
            if not isinstance(payload, bytes):
                payload = json.dumps(payload).encode()
            clients[-1].on_message(clients[-1], None, SimpleNamespace(
                topic=f"vuqube/cmd/{name}", payload=payload, retain=retain))
            for _ in range(10):
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(
                scenario(client, controller, clients, send), 10)
        finally:
            await client.close()
        assert asyncio.all_tasks() == {asyncio.current_task()}
    asyncio.run(main())


def test_retained_commands_are_ignored_and_others_answered():
    async def scenario(client, controller, clients, send):
        await send("goto", {"id": "a", "az": 90}, retain=True)
        assert controller.calls == []
        await send("goto", {"id": "b", "az": 90})
        assert clients[0].replies() == [("b", {"ok": True, "az": 90})]
    run(scenario)


def test_bad_payloads_get_an_error_and_no_action():
    async def scenario(client, controller, clients, send):
        for payload in (b"{", b"[1]", b"x" * 20000):
            await send("goto", payload)
        await send("goto", {"id": "x/#", "az": 1, "speed": 2})
        await send("raw", {"id": "r"})
        assert controller.calls == []
        assert [(name, reply["error"]) for name, reply in clients[0].replies()] == [
            ("_", "invalid")] * 4 + [("r", "unknown_command")]
    run(scenario)


def test_limits_give_the_controller_code():
    async def scenario(client, controller, clients, send):
        await send("goto", {"id": "1", "az": 999})
        assert clients[0].replies()[0][1]["error"] == "out_of_limits"
    run(scenario)


def test_commands_are_bounded_and_stop_is_not_held_up():
    async def scenario(client, controller, clients, send):
        for number in range(mqtt.MAX_COMMANDS + 1):
            await send("goto", {"id": str(number), "az": 100})
        assert clients[0].replies()[0][1]["error"] == "busy"
        await send("stop", b"")
        assert controller.calls[-1] == "stop"
        assert clients[0].replies()[-1][1]["message"] == "nothing was moving"
        controller.release.set()
    run(scenario)


def test_last_will_status_and_state_topics():
    async def scenario(client, controller, clients, send):
        paho = clients[0]
        assert ("will_set", ("vuqube/status", "offline")) in paho.calls
        paho.on_connect(paho, None, None, 0, None)
        await asyncio.sleep(0.05)
        topics = [topic for topic, *_ in paho.published]
        assert "vuqube/status" in topics and "vuqube/state/position" in topics
        assert all(retain for *_, retain in paho.published)
        await asyncio.sleep(0.05)
        assert len(paho.published) == len(topics)  # unchanged, so not sent again
    with mock.patch.object(mqtt, "PUBLISH_S", 0.01):
        run(scenario)


def test_changed_broker_settings_reconnect():
    async def scenario(client, controller, clients, send):
        client.configure(Config().update(ON | {"scan.samples": 5}))
        client.configure(Config().update(ON | {"mqtt.prefix": "dish"}))
        await asyncio.sleep(0.05)
        assert len(clients) == 2 and "loop_stop" in clients[0].calls
        assert clients[0].published[-1][:2] == ("vuqube/status", "offline")
        assert ("will_set", ("dish/status", "offline")) in clients[1].calls
        await client.configure(Config())
        await asyncio.sleep(0.05)
        assert len(clients) == 2 and "loop_stop" in clients[1].calls
    run(scenario)


def test_a_missing_broker_does_not_block():
    async def main():
        client = mqtt.MqttClient(Controller(), Config().update(
            ON | {"mqtt.host": "127.0.0.1", "mqtt.port": 1}))
        async with asyncio.timeout(10):
            await client.start()
            await asyncio.sleep(0.1)
            with pytest.raises(PowerSwitchFailed):
                await client.power_off()
            await client.close()
    asyncio.run(main())


def test_config_refuses_protected_keys():
    applied = []

    async def apply(changes):
        applied.append(changes)

    async def scenario(client, controller, clients, send):
        for key in ("access.token", "mqtt.host", "power.method", "serial.port", "new.key"):
            await send("config", {"id": "c", "changes": {key: "x", "scan.samples": 4}})
        await send("config", {"id": "d", "changes": {"scan.samples": 4}})
        assert applied == [{"scan.samples": 4}]
        assert [reply["ok"] for _, reply in clients[0].replies()] == [False] * 5 + [True]
    run(scenario, apply_config=apply)


def test_power_off_confirmed_and_unconfirmed():
    async def scenario(client, controller, clients, send):
        await client.power_off()
        assert clients[0].published[-1] == ("socket/set", "OFF", 1, False)
        clients[0].confirm = False
        with pytest.raises(PowerSwitchFailed):
            await client.power_off()
        await asyncio.sleep(0.05)
        assert len(clients) == 2  # a fresh client does not repeat the message
    run(scenario)


def test_a_scan_stays_within_limits_that_are_not_whole_degrees():
    specs = []

    class Scans:
        def progress(self):
            return None

        async def begin(self, spec):
            specs.append(spec)
            return "s1"

    async def scenario(client, controller, clients, send):
        client.configure(Config().update(ON | {"limits.el_min": 20.5}))
        await send("scan/start", {"id": "1", "az_min": 100, "az_max": 140})
        assert clients[-1].replies()[-1][1] == {"ok": True, "scan": "s1"}
        assert (specs[0].el_min, specs[0].el_max) == (21, 44)
    run(scenario, scans=Scans())
