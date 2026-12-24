"""The routes for sky scans and satellite scans, on the simulated dish."""
import asyncio

from aiohttp.test_utils import TestClient, TestServer

from vuqube.api import ConfigStore, create_app
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.driver import Dish
from vuqube.satscan import SatScan
from vuqube.scan import ScanEngine
from vuqube.simulator import SimTransport

TOKEN = "correct-horse-battery"
SMALL = {"az_min": 80, "az_max": 100, "el_min": 31, "el_max": 33}
LONG = {"az_min": 10, "az_max": 350, "el_min": 20, "el_max": 40}
MISSING = "20260101-000000-abcd"


def run(scenario, tmp_path):
    """Run `scenario(ask, controller)`, where `ask` returns the JSON or text of an answer."""
    async def main():
        config = Config().update({"access.token": TOKEN})
        controller = Controller(Dish(SimTransport(speed=20)), config, tmp_path)
        await controller.start()
        scans = ScanEngine(controller, tmp_path)
        await scans.start()
        app = create_app(controller, ConfigStore(config, tmp_path / "config.json"), scans,
                         SatScan(controller, scans, tmp_path))
        try:
            async with TestClient(TestServer(app),
                                  headers={"Authorization": f"Bearer {TOKEN}"}) as client:
                async def ask(method, path, status=200, body=None):
                    options = {} if method == "GET" else {"json": body or {}}
                    async with client.request(method, "/api/" + path, **options) as response:
                        assert response.status == status, await response.text()
                        if response.content_type == "application/json":
                            return await response.json()
                        return await response.text()

                async with asyncio.timeout(30):
                    while controller.snapshot()["state"] != "idle" \
                            or not controller.snapshot()["el"]["available"]:
                        await asyncio.sleep(0.01)
                    await scenario(ask, controller)
        finally:
            await scans.close()
            await controller.close()
    asyncio.run(main())


async def in_state(ask, id, state):
    while (meta := await ask("GET", f"scans/{id}"))["state"] != state:
        await asyncio.sleep(0.02)
    return meta


def test_a_scan_from_start_to_deletion(tmp_path):
    async def scenario(ask, controller):
        id = (await ask("POST", "scans", 201, SMALL))["id"]
        meta = await in_state(ask, id, "done")
        lines = (await ask("GET", f"scans/{id}/points.csv")).splitlines()
        assert lines[0] == "row,ts,az,el,rf" and len(lines) == meta["points"] + 1 > 10
        listing = await ask("GET", "scans")
        assert [m["id"] for m in listing["scans"]] == [id]
        assert listing["progress"]["percent"] == 100
        await ask("DELETE", f"scans/{id}")
        assert (await ask("GET", "scans"))["scans"] == []
    run(scenario, tmp_path)


def test_estimate_fills_in_the_defaults_and_starts_nothing(tmp_path):
    async def scenario(ask, controller):
        answer = await ask("POST", "scans/estimate", body={"el_min": 20, "el_max": 29})
        assert answer["rows"] == 10 and answer["seconds"] > 60
        assert answer["spec"]["az_min"] == 5 and answer["spec"]["az_max"] == 355
        assert (await ask("GET", "scans"))["scans"] == []
    run(scenario, tmp_path)


def test_bad_regions_are_refused(tmp_path):
    async def scenario(ask, controller):
        for path in ("scans", "scans/estimate"):
            assert (await ask("POST", path, 400, SMALL | {"el_max": 60}))["error"] \
                == "out_of_limits"
            await ask("POST", path, 400, SMALL | {"az_max": 70})
            await ask("POST", path, 400, SMALL | {"speed": 3})
    run(scenario, tmp_path)


def test_pause_resume_and_cancel(tmp_path):
    async def scenario(ask, controller):
        id = (await ask("POST", "scans", 201, LONG))["id"]
        await ask("POST", "scans", 409, SMALL)
        assert (await ask("POST", f"scans/{id}/pause"))["state"] == "paused"
        assert (await ask("POST", f"scans/{id}/pause", 409))["error"] == "scan_state"
        while controller.snapshot()["state"] != "idle":
            await asyncio.sleep(0.01)
        assert (await ask("POST", f"scans/{id}/resume"))["state"] == "running"
        await ask("DELETE", f"scans/{id}", 409)
        assert (await ask("POST", f"scans/{id}/cancel"))["state"] == "cancelled"
    run(scenario, tmp_path)


def test_commands_for_another_scan_leave_the_running_one_alone(tmp_path):
    async def scenario(ask, controller):
        first = (await ask("POST", "scans", 201, SMALL))["id"]
        await in_state(ask, first, "done")
        while controller.snapshot()["state"] != "idle":
            await asyncio.sleep(0.01)
        second = (await ask("POST", "scans", 201, LONG))["id"]
        for action in ("pause", "cancel"):
            await ask("POST", f"scans/{first}/{action}", 409)
        assert (await ask("GET", f"scans/{second}"))["state"] == "running"
    run(scenario, tmp_path)


def test_unknown_scans_are_not_found(tmp_path):
    async def scenario(ask, controller):
        for id in (MISSING, "..%2F..%2Fconfig.json"):
            for method, path in (("GET", ""), ("GET", "/points.csv"), ("DELETE", ""),
                                 ("POST", "/pause"), ("POST", "/resume")):
                await ask(method, f"scans/{id}{path}", 404)
        await ask("GET", f"satscan/{MISSING}", 404)
    run(scenario, tmp_path)


def test_satellite_scan_needs_a_site(tmp_path):
    async def scenario(ask, controller):
        plan = await ask("GET", "satscan")
        assert plan["region"] is None and "site" in plan["problem"]
        await ask("POST", "satscan", 400)
    run(scenario, tmp_path)


def test_alignment_is_proposed_but_not_saved(tmp_path):
    async def scenario(ask, controller):
        await ask("PATCH", "config", body={"site.latitude": 50, "site.longitude": 8})
        id = (await ask("POST", "scans", 201, SMALL))["id"]
        await in_state(ask, id, "done")
        found = await ask("GET", f"satscan/{id}")
        assert found["scan_id"] == id and not found["aligned"]
        await ask("POST", f"satscan/{id}/align", 400, {"peak": 99, "longitude": 19.2})
        await ask("POST", f"satscan/{id}/align", 400, {"peak": "0"})
        assert not (await ask("GET", "config"))["config"]["orientation.aligned"]
    run(scenario, tmp_path)
