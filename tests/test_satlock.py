"""Locking onto TV satellites, on the simulated dish."""
import asyncio
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pytest import approx, raises

from vuqube import simulator, stopping
from vuqube.api import ConfigStore, create_app
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.driver import Dish
from vuqube.errors import Busy, OutOfLimits
from vuqube.lock_api import add_lock_routes
from vuqube.satlock import SatLock
from vuqube.satscan import SatScan
from vuqube.scan import NotPossible, ScanEngine
from vuqube.simulator import SimTransport

TOKEN = "correct-horse-battery"
ALIGNED = {"site.latitude": simulator.SITE[0], "site.longitude": simulator.SITE[1],
           "orientation.heading_offset": simulator.HEADING_OFFSET,
           "orientation.aligned": True, "telemetry.idle_hz": 5}
SOURCES = dict(zip(simulator.SATELLITES, simulator.ARC))


def run(scenario, tmp_path, **changes):
    """Run `scenario(tv, controller, sim)`; no task may be left."""
    async def main():
        sim = SimTransport(speed=20)
        config = Config().update(ALIGNED | {k.replace("__", "."): v
                                            for k, v in changes.items()})
        controller = Controller(Dish(sim), config, tmp_path)
        await controller.start()
        scans = ScanEngine(controller, tmp_path)
        await scans.start()
        tv = SatLock(controller, scans, SatScan(controller, scans, tmp_path), tmp_path)
        await tv.start()
        try:
            async with asyncio.timeout(30):
                await until(lambda: controller.snapshot()["state"] == "idle"
                            and controller.snapshot()["el"]["available"]
                            and controller.snapshot()["lnb_volts"]["available"])
                await scenario(tv, controller, sim)
        finally:
            await tv.close()
            await scans.close()
            await controller.close()
            assert asyncio.all_tasks() == {asyncio.current_task()}
    # The clock runs fast, so a hold can be late for no reason of its own.
    limits = {axis: 4 * limit for axis, limit in stopping._PROMPT.items()}
    with mock.patch.object(stopping, "_PROMPT", limits):
        asyncio.run(main())


async def until(condition):
    while not condition():
        await asyncio.sleep(0.005)


async def reaches(tv, *states):
    await until(lambda: tv.state()["state"] in states)
    return tv.state()


async def locked(tv, longitude, **options):
    await tv.lock(longitude, **options)
    state = await reaches(tv, "locked", "failed")
    assert state["state"] == "locked", state
    return state


# 23.5E stands between two stronger neighbours, all within the scanned region.
@pytest.mark.parametrize("longitude", [23.5, 19.2])
def test_the_chosen_satellite_among_several_is_locked(tmp_path, longitude):
    async def scenario(tv, controller, sim):
        seen = []

        async def follow():
            async for state in tv.subscribe():
                if state["state"] not in seen:
                    seen.append(state["state"])
        follower = asyncio.create_task(follow())
        state = await locked(tv, longitude, volts=13, tone=True)
        source = SOURCES[longitude]
        assert sim.position == approx((source.az, source.el), abs=1.6)
        assert state["satellite"]["longitude"] == longitude
        assert state["rf"] > state["background"] + 50
        snapshot = controller.snapshot()
        assert (snapshot["lnb_volts"]["value"], snapshot["lnb_tone"]["value"]) == (13, True)
        assert snapshot["owner"] is None
        meta = tv._scans.meta(state["scan_id"])
        assert meta["state"] == "done" and meta["rows"] <= 8
        await tv.cancel()
        assert tv.state()["state"] == "idle"
        await tv.close()
        await follower
        assert seen[:3] == ["scanning", "pointing", "locked"]
    run(scenario, tmp_path)


def test_out_of_reach_is_refused_with_the_position(tmp_path):
    async def scenario(tv, controller, sim):
        with raises(OutOfLimits, match=r"Astra 1 .* azimuth 108\.\d, elevation 32\.\d"):
            await tv.lock(19.2)
        with raises(OutOfLimits, match="below the horizon"):
            await tv.lock(-119.0)
        with raises(ValueError, match="no satellite"):
            await tv.lock(20.7)
        assert tv.state()["state"] == "idle" and not tv._scans.list()
    run(scenario, tmp_path, limits__az_max=100)


def test_an_alignment_is_needed(tmp_path):
    async def scenario(tv, controller, sim):
        assert "Not aligned" in tv.satellites()["problem"]
        with raises(ValueError, match="Not aligned"):
            await tv.lock(19.2)
    run(scenario, tmp_path, orientation__aligned=False)


def test_lnb_and_receiver_are_set_before_the_scan(tmp_path):
    async def scenario(tv, controller, sim):
        with raises(ValueError):
            await tv.lock(19.2, volts=12)
        await controller.set_lnb(0, False)
        with mock.patch.object(controller, "tune", wraps=controller.tune) as tune:
            await tv.lock(19.2)
            tune.assert_awaited_once_with(1744, 21998, 3, 0)
            state = tv.state()
            assert state["setup"]["tuned"] and "11494 H, 18 V, tone off" in state["setup"]["text"]
            assert sim._lnb == (18, False)
            await tv.cancel()
            await until(lambda: controller.snapshot()["state"] == "idle")
            await tv.lock(19.2, volts=13)  # the operator's choice wins
            tune.assert_awaited_with(1744, 21998, 3, 1)
            assert sim._lnb == (13, False)
            await tv.cancel()
            await until(lambda: controller.snapshot()["state"] == "idle")
            await tv.lock(26.0)  # no transponder is known
            assert tune.await_count == 2 and sim._lnb == (18, True)
            assert "not tuned: no reference" in tv.state()["message"]
    run(scenario, tmp_path)


def test_a_wrong_lnb_state_ends_it_before_anything_moves(tmp_path, monkeypatch):
    monkeypatch.setattr(simulator, "_LNB_BY_POLARITY", [(13, True)] * 4)

    async def scenario(tv, controller, sim):
        with raises(NotPossible, match="reports 13 V, tone on instead of 18 V, tone off"):
            await tv.lock(19.2)
        assert tv.state()["state"] == "failed" and not tv._scans.list()
        assert not any(controller.snapshot()["moving"].values())
    run(scenario, tmp_path)


def test_a_changed_lnb_ends_the_lock(tmp_path):
    async def scenario(tv, controller, sim):
        await locked(tv, 19.2)
        await controller.set_lnb(13, False)
        state = await reaches(tv, "idle")
        assert "LNB was changed" in state["message"] and state["setup"] is None
    run(scenario, tmp_path)


def test_a_stronger_peak_further_away_is_not_taken(tmp_path, monkeypatch):
    monkeypatch.setattr(simulator, "ARC", [SOURCES[23.5]])

    async def scenario(tv, controller, sim):
        await tv.lock(19.2)
        state = await reaches(tv, "locked", "failed")
        assert state["state"] == "failed" and "no signal found" in state["message"]
        assert state["peak"] is None and controller.snapshot()["state"] == "idle"
    run(scenario, tmp_path)


def test_stop_ends_the_lock_for_good(tmp_path):
    async def scenario(tv, controller, sim):
        await tv.lock(19.2)
        with raises(Busy):
            await tv.lock(13.0)
        await until(lambda: tv._scans.progress()["row"] >= 2)
        await controller.stop()
        state = await reaches(tv, "failed", "locked")
        assert state["state"] == "failed" and "stopped" in state["message"]
        assert tv._scans.meta(state["scan_id"])["state"] == "paused"
        await until(lambda: controller.snapshot()["state"] == "idle")
        place = sim.position
        await sim.sleep(5)
        assert sim.position == approx(place, abs=0.3)
    run(scenario, tmp_path)


def test_stop_while_nothing_moves_prevents_the_pointing(tmp_path):
    async def scenario(tv, controller, sim):
        def stopped_meanwhile(path):
            asyncio.run_coroutine_threadsafe(controller.stop(), loop).result()
            return read(path)
        from vuqube import satlock
        loop, read = asyncio.get_running_loop(), satlock._read_points
        with mock.patch.object(satlock, "_read_points", stopped_meanwhile):
            await tv.lock(19.2)
            state = await reaches(tv, "failed", "locked")
        assert state["state"] == "failed" and "stopped" in state["message"]
        assert not any(controller.snapshot()["moving"].values())
    run(scenario, tmp_path)


def test_cancel_during_the_scan(tmp_path):
    async def scenario(tv, controller, sim):
        await tv.lock(19.2)
        scan_id = tv.state()["scan_id"]
        await tv.cancel()
        assert tv.state()["state"] == "idle"
        assert tv._scans.meta(scan_id)["state"] == "cancelled"
    run(scenario, tmp_path)


def test_lost_and_recovered_signal_then_moved_away(tmp_path, monkeypatch):
    async def scenario(tv, controller, sim):
        await locked(tv, 13.0)
        sources = simulator.ARC
        monkeypatch.setattr(simulator, "ARC", [])
        place = sim.position
        await reaches(tv, "signal_lost")
        assert sim.position == approx(place, abs=0.5)
        monkeypatch.setattr(simulator, "ARC", sources)
        await reaches(tv, "locked")
        await controller.goto(az=100)
        state = await reaches(tv, "idle")
        assert "moved" in state["message"] and state["satellite"] is None
    run(scenario, tmp_path)


def test_routes(tmp_path):
    async def scenario(tv, controller, sim):
        config = controller._config.update({"access.token": TOKEN})
        app = create_app(controller, ConfigStore(config, tmp_path / "config.json"))
        add_lock_routes(app, tv)
        async with TestClient(TestServer(app),
                              headers={"Authorization": f"Bearer {TOKEN}"}) as client:
            answer = await (await client.get("/api/tv")).json()
            astra = next(s for s in answer["satellites"] if s["longitude"] == 19.2)
            assert answer["problem"] is None and astra["within_reach"]
            for body in ({}, {"longitude": "x"}, {"longitude": 19.2, "volts": 5},
                         {"longitude": -119.0}):
                assert (await client.post("/api/tv/lock", json=body)).status == 400
            good = {"longitude": 19.2, "volts": 18, "tone": False}
            answer = await (await client.post("/api/tv/lock", json=good)).json()
            assert answer["ok"] and answer["setup"] == astra["setup"]
            assert (await client.post("/api/tv/lock", json=good)).status == 409
            state = await (await client.get("/api/tv/state")).json()
            assert state["state"] == "scanning" and state["scan_id"]
            assert (await client.post("/api/tv/cancel", json={})).status == 200
            assert (await (await client.get("/api/tv/state")).json())["state"] == "idle"
    run(scenario, tmp_path)
