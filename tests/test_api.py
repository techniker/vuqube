"""The HTTP API on the simulated dish."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from vuqube import api, errors
from vuqube.api import ConfigStore, create_app
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.driver import Dish
from vuqube.simulator import SimTransport

TOKEN = "correct-horse-battery"
OPEN = {("POST", "/api/login")}


def run(scenario, tmp_path, token=TOKEN, faults=("tuner_dead",)):
    """Run `scenario(client, controller)`; the client sends the token."""
    async def main():
        config = Config().update({"access.token": token, "mqtt.password": "hush"})
        controller = Controller(Dish(SimTransport(speed=20, faults=faults)), config, tmp_path)
        await controller.start()
        app = create_app(controller, ConfigStore(config, tmp_path / "config.json"))
        headers = {"Authorization": f"Bearer {TOKEN}"}
        try:
            async with TestClient(TestServer(app), headers=headers) as client:
                await asyncio.wait_for(scenario(client, controller), 20)
        finally:
            await controller.close()
    asyncio.run(main())


async def ask(client, method, path, status, body=None, **options):
    if method != "GET":
        options["json"] = body or {}
    async with client.request(method, "/api/" + path, **options) as response:
        assert response.status == status, await response.text()
        return await response.json()


def test_every_route_needs_the_token(tmp_path):
    async def scenario(client, controller):
        routes = {(route.method, route.resource.canonical)
                  for route in client.app.router.routes()
                  if route.resource.canonical.startswith("/api")}
        assert len(routes) > 15
        for method, path in routes - OPEN - {("HEAD", p) for _, p in routes}:
            if method == "*":
                continue
            await ask(client, method, path.removeprefix("/api/"), 401,
                      headers={"Authorization": ""})
    run(scenario, tmp_path)


def test_an_empty_token_admits_nobody(tmp_path):
    async def scenario(client, controller):
        await ask(client, "GET", "status", 401, headers={"Authorization": "Bearer "})
        await ask(client, "POST", "login", 401, {"token": ""})
    run(scenario, tmp_path, token="")


def test_login_sets_a_cookie_without_the_token(tmp_path):
    async def scenario(client, controller):
        anonymous = {"Authorization": ""}
        async with client.post("/api/login", json={"token": TOKEN},
                               headers=anonymous) as response:
            cookie = response.headers["Set-Cookie"]
            assert response.status == 200
        assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and TOKEN not in cookie
        value = cookie.split(";")[0]
        client.session.cookie_jar.clear()
        await ask(client, "GET", "status", 200, headers=anonymous | {"Cookie": value})
        await ask(client, "GET", "status", 401, headers=anonymous | {"Cookie": value + "0"})
    run(scenario, tmp_path)


def test_wrong_tokens_are_limited_but_the_right_one_still_stops_the_dish(tmp_path):
    async def scenario(client, controller):
        wrong = {"Authorization": "Bearer guess"}
        for _ in range(2):
            await ask(client, "POST", "login", 401, {"token": "guess"})
        for _ in range(3):
            await ask(client, "GET", "status", 401, headers=wrong)
        await ask(client, "GET", "status", 429, headers=wrong)
        await ask(client, "POST", "login", 429, {"token": "guess"})
        await ask(client, "POST", "stop", 200)
    run(scenario, tmp_path)


def test_the_record_of_wrong_tokens_is_bounded(monkeypatch):
    monkeypatch.setattr(api, "MAX_ADDRESSES", 3)
    config = Config().update({"access.token": TOKEN})
    guarded = api.Api(None, SimpleNamespace(config=config))
    for number in range(10):
        with pytest.raises(api.ApiError):
            guarded._check_token(SimpleNamespace(remote=f"10.0.0.{number}"), "guess")
    assert list(guarded._failures) == ["10.0.0.7", "10.0.0.8", "10.0.0.9"]


def test_a_stored_password_is_not_sent_to_another_broker(tmp_path):
    async def scenario(client, controller):
        for change in ({"mqtt.host": "elsewhere"}, {"mqtt.port": 1}, {"mqtt.tls": True}):
            reply = await ask(client, "PATCH", "config", 400, change)
            assert list(reply["errors"]) == ["mqtt.password"]
            await ask(client, "PATCH", "config", 200, change | {"mqtt.password": "hush"})
        await ask(client, "PATCH", "config", 200, {"mqtt.host": "elsewhere"})
    run(scenario, tmp_path)


def test_changes_need_json_of_limited_size(tmp_path):
    async def scenario(client, controller):
        async with client.post("/api/goto", data='{"az": 100}',
                               headers={"Content-Type": "text/plain"}) as response:
            assert response.status == 415
        await ask(client, "POST", "raw", 413, {"text": "x" * 100_000})
        async with client.post("/api/goto", data="[1", headers={
                "Content-Type": "application/json"}) as response:
            assert response.status == 400
            assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    run(scenario, tmp_path)


def test_refusals_of_the_dish(tmp_path):
    async def scenario(client, controller):
        for path, body, status, code in (
                ("goto", {"az": 400}, 400, "out_of_limits"),
                ("goto", {}, 400, "invalid"),
                ("goto", {"elevation": 30}, 400, "invalid"),
                ("goto", {"az": "100"}, 400, "invalid"),
                ("nudge", {"axis": "az", "direction": "up"}, 400, "invalid"),
                ("lnb", {"volts": 12, "tone": False}, 400, "invalid"),
                ("raw", {"text": "reset"}, 423, "locked"),
                ("emergency-off", {}, 409, "no_power_switch")):
            assert (await ask(client, "POST", path, status, body))["error"] == code
        await ask(client, "GET", "nowhere", 404)
        await ask(client, "GET", "nowhere", 401, headers={"Authorization": ""})
        while controller.snapshot()["state"] != "idle":  # until it is seen at rest
            await asyncio.sleep(0.01)
        lease = controller.acquire("scan")
        assert (await ask(client, "POST", "goto", 409, {"az": 100}))["error"] == "busy"
        lease.release()
    run(scenario, tmp_path)


@pytest.mark.parametrize("error, status", [
    (errors.Faulted("x"), 409), (errors.Stopped("x"), 409), (errors.Unreachable("x"), 503),
    (errors.PowerSwitchFailed("x"), 502), (errors.BackupFailed("x"), 500)])
def test_errors_and_their_status(error, status):
    known = api._translate(error)
    assert (known.status, known.code) == (status, error.code)


def test_the_api_answers_while_the_dish_is_unplugged(tmp_path):
    async def scenario(client, controller):
        assert (await ask(client, "GET", "status", 200))["link"] == "down"
        assert (await ask(client, "POST", "goto", 503, {"az": 100}))["error"] == "link_down"
    run(scenario, tmp_path, faults=("unplug",))


def test_goto_then_stop(tmp_path):
    async def scenario(client, controller):
        assert await ask(client, "POST", "goto", 200, {"az": 200}) == {"az": 200}
        reply = await ask(client, "POST", "stop", 200)
        assert "az" in reply["held"] | reply["unconfirmed"] and reply["message"]
    run(scenario, tmp_path)


def test_stop_runs_on_when_the_request_is_cancelled():
    async def main():
        finished = asyncio.Event()

        async def stop():
            await asyncio.sleep(0.02)
            finished.set()
        request = asyncio.create_task(api.to_completion(stop()))
        await asyncio.sleep(0.01)
        request.cancel()
        await asyncio.wait_for(finished.wait(), 1)
    asyncio.run(main())


def test_a_change_of_the_configuration_is_saved_and_applied(tmp_path):
    async def scenario(client, controller):
        reply = await ask(client, "PATCH", "config", 200,
                          {"limits.az_max": 100, "access.port": 8081})
        assert reply["restart_required"] == ["access.port"]
        assert reply["config"]["limits.az_max"] == 100
        assert reply["config"]["mqtt.password"] == {"set": True}
        await ask(client, "POST", "goto", 400, {"az": 120})
        saved = json.loads((tmp_path / "config.json").read_text())
        assert saved["limits"]["az_max"] == 100
        text = json.dumps(await ask(client, "GET", "config", 200))
        assert TOKEN not in text and "hush" not in text
    run(scenario, tmp_path)


def test_a_bad_change_names_the_fields_and_changes_nothing(tmp_path):
    async def scenario(client, controller):
        reply = await ask(client, "PATCH", "config", 400,
                          {"limits.az_max": 999, "limits.el_max": 40, "nonsense": 1})
        assert set(reply["errors"]) == {"limits.az_max", "nonsense"}
        for token in ("", "short", "sixteen or more, but spaces"):
            reply = await ask(client, "PATCH", "config", 400, {"access.token": token})
            assert set(reply["errors"]) == {"access.token"}
        config = (await ask(client, "GET", "config", 200))["config"]
        assert config["limits.el_max"] == 44
        assert not (tmp_path / "config.json").exists()
    run(scenario, tmp_path)


def test_a_new_token_ends_old_sessions(tmp_path):
    async def scenario(client, controller):
        async with client.ws_connect("/api/ws") as ws:
            await ask(client, "PATCH", "config", 200, {"access.token": "another-token-1234"})
            async for _ in ws:
                pass
        await ask(client, "GET", "status", 401)
        await ask(client, "GET", "status", 200,
                  headers={"Authorization": "Bearer another-token-1234"})
    run(scenario, tmp_path)


def test_the_websocket_sends_log_snapshots_and_events(tmp_path):
    async def scenario(client, controller):
        origin = str(client.make_url("/")).rstrip("/")
        async with client.ws_connect("/api/ws", origin=origin) as ws:
            first = await ws.receive_json()
            assert first["type"] == "log" and set(first["data"]) == {"events", "console"}
            await ask(client, "POST", "goto", 200, {"az": 100})
            seen = {}
            while not {"snapshot", "event", "console"} <= seen.keys():
                message = await ws.receive_json()
                seen[message["type"]] = message["data"]
            assert "state" in seen["snapshot"] and seen["event"]["kind"] == "info"
        with pytest.raises(WSServerHandshakeError) as refused:
            await client.ws_connect("/api/ws", origin="http://elsewhere.example")
        assert refused.value.status == 403
    run(scenario, tmp_path)


def test_static_files_are_public(tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("page")
    (tmp_path / "secret").write_text("secret")
    monkeypatch.setattr(api, "WEB", web)

    async def scenario(client, controller):
        for path, status in (("/", 200), ("/index.html", 200), ("/%2e%2e/secret", 404),
                             ("/api/status", 401), ("/%61pi/status", 401)):
            async with client.get(path, headers={"Authorization": ""}) as response:
                assert response.status == status, path
    run(scenario, tmp_path)
