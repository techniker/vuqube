"""Sky scans on the simulated dish."""
import asyncio
import json
import shutil
from unittest import mock

import pytest
from pytest import raises

from vuqube import scan, simulator, stopping
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.driver import Dish, moves_dish
from vuqube.errors import Busy, OutOfLimits, Stopped
from vuqube.scan import (NotPossible, ScanEngine, ScanSpec, StorageError, UnknownScan,
                         estimate, load_points)
from vuqube.simulator import Peak, SimTransport

SMALL = dict(az_min=100, az_max=140, el_min=31, el_max=39)


@pytest.fixture(autouse=True)
def one_bright_spot(monkeypatch):
    monkeypatch.setattr(simulator, "PEAK", Peak(120.0, 35.0, 700))
    monkeypatch.setattr(simulator, "ARC", [])


def run(scenario, tmp_path, speed=40):
    """Run `scenario(engine, controller, sim)`; no task may be left."""
    async def main():
        sim = SimTransport(speed=speed)
        controller = Controller(Dish(sim), Config(), tmp_path)
        await controller.start()
        engine = ScanEngine(controller, tmp_path)
        await engine.start()
        try:
            async with asyncio.timeout(30):
                await until(lambda: controller.snapshot()["state"] == "idle"
                            and controller.snapshot()["el"]["available"])
                return await scenario(engine, controller, sim)
        finally:
            await engine.close()
            await controller.close()
            assert asyncio.all_tasks() == {asyncio.current_task()}
    # The clock runs fast, so a hold can be late for no reason of its own.
    limits = {axis: 4 * limit for axis, limit in stopping._PROMPT.items()}
    with mock.patch.object(stopping, "_PROMPT", limits):
        return asyncio.run(main())


async def until(condition):
    while not condition():
        await asyncio.sleep(0.002)


async def ended(engine, id):
    await until(lambda: engine.meta(id)["state"] != "running")
    await until(lambda: engine._task is None)
    return engine.meta(id)


async def reaches_row(engine, row):
    await until(lambda: engine.progress()["row"] >= row and engine._row_points)


async def resume_at_rest(engine, controller, id):
    await until(lambda: controller.snapshot()["state"] == "idle"
                and not controller.snapshot()["notice"])
    await engine.resume(id)


def rows_of(path):
    return [point[0] for point in load_points(path)]


@pytest.mark.parametrize("options", [
    dict(SMALL, el_step=2),
    dict(az_min=117, az_max=123, el_min=33, el_max=37, mode="precise", settle_s=0.2)])
def test_a_bright_spot_is_found_with_sweeps_in_one_direction(tmp_path, options):
    async def scenario(engine, c, sim):
        spec = ScanSpec(**options)
        sim.log.clear()
        started = sim.now()
        id = await engine.begin(spec)
        meta = await ended(engine, id)
        assert (meta["state"], meta["rows_done"]) == ("done", len(spec.rows))
        assert estimate(spec) == pytest.approx(sim.now() - started, rel=0.5)
        points = load_points(engine.points_path(id))
        assert len(points) == meta["points"]
        _, _, az, el, _ = max(points, key=lambda point: point[4])
        assert az == pytest.approx(120, abs=1.5) and el == pytest.approx(35, abs=1.5)
        for row, elevation in enumerate(spec.rows):
            azimuths = [point[2] for point in points if point[0] == row]
            assert all(b > a - 0.4 for a, b in zip(azimuths, azimuths[1:]))
            assert azimuths[0] < spec.az_min + 3 and azimuths[-1] > spec.az_max - 1.5
            assert spec.az_min - 1 < azimuths[0] and azimuths[-1] < spec.az_max + 1
        elevations = [int(line.split()[1]) for line in sim.log if line.startswith("elangle")]
        assert elevations == list(spec.rows)
        progress = engine.progress()
        assert (progress["state"], progress["percent"], progress["eta_s"]) == ("done", 100, None)
        assert c.snapshot()["state"] == "idle"
    run(scenario, tmp_path, speed=20)


def test_a_paused_scan_continues_at_its_unfinished_row(tmp_path):
    async def scenario(engine, c, sim):
        id = await engine.begin(ScanSpec(**SMALL, el_step=4))
        with raises(Busy):
            await engine.begin(ScanSpec(**SMALL))
        with raises(NotPossible):
            await engine.delete(id)
        await reaches_row(engine, 2)
        await engine.pause()
        assert engine.meta(id)["state"] == "paused" and engine.meta(id)["rows_done"] == 1
        with raises(NotPossible):
            await engine.pause()
        first = [p for p in load_points(engine.points_path(id)) if p[0] == 0]
        await resume_at_rest(engine, c, id)
        assert (await ended(engine, id))["state"] == "done"
        points = load_points(engine.points_path(id))
        assert [p for p in points if p[0] == 0] == first
        rows = rows_of(engine.points_path(id))
        assert rows == sorted(rows) and set(rows) == {0, 1, 2}
        stamps = [p[1] for p in points]
        assert stamps == sorted(stamps) and len(points) == engine.meta(id)["points"]
    run(scenario, tmp_path)


def test_a_restart_leaves_the_scan_paused_and_the_dish_alone(tmp_path):
    async def interrupted(engine, c, sim):
        id = await engine.begin(ScanSpec(**SMALL, el_step=4))
        await reaches_row(engine, 2)
        shutil.copytree(tmp_path / "a", tmp_path / "b")  # as a power failure leaves it
        return id

    async def restarted(engine, c, sim):
        assert not [line for line in sim.log if moves_dish(line)]
        meta = engine.meta(id)
        assert (meta["state"], meta["message"]) == ("paused", "interrupted by a restart")
        assert engine.progress()["id"] == id and engine.progress()["row"] == 2
        assert engine.points_path(id).read_text().endswith("\n")
        await engine.resume(id)
        assert (await ended(engine, id))["state"] == "done"
        assert "elangle 31" not in sim.log
        rows = rows_of(engine.points_path(id))
        assert rows == sorted(rows) and set(rows) == {0, 1, 2}

    id = run(interrupted, tmp_path / "a")
    with open(tmp_path / "b" / "scans" / id / "points.csv", "a") as file:
        file.write("1,17979106")
    run(restarted, tmp_path / "b")


@pytest.mark.parametrize("ending, word", [("stop", "stop"), ("unplug", "connection")])
def test_stop_and_a_lost_link_pause_the_scan(tmp_path, ending, word):
    async def scenario(engine, c, sim):
        id = await engine.begin(ScanSpec(**SMALL, el_step=4))
        await until(lambda: engine._row_points)
        if ending == "stop":
            await c.stop()
        else:
            sim.set_fault("unplug")
        meta = await ended(engine, id)
        assert meta["state"] == "paused" and word in meta["message"]
        assert engine.progress()["message"] == meta["message"]
        sim.set_fault("unplug", False)
        await resume_at_rest(engine, c, id)
        assert (await ended(engine, id))["state"] == "done"
    run(scenario, tmp_path)


def test_a_write_error_pauses_the_scan_with_its_message(tmp_path):
    async def scenario(engine, c, sim):
        id = await engine.begin(ScanSpec(**SMALL, el_step=4))
        with mock.patch.object(scan, "_append", side_effect=OSError(28, "No space left")):
            meta = await ended(engine, id)
            await until(lambda: c.snapshot()["state"] == "idle")
            with raises(StorageError):
                await engine.begin(ScanSpec(**SMALL))
        assert meta["state"] == "paused" and "No space left" in meta["message"]
        await resume_at_rest(engine, c, id)
        assert (await ended(engine, id))["state"] == "done"
    run(scenario, tmp_path)


def test_a_row_with_an_unusable_reading_is_repeated(tmp_path):
    async def scenario(engine, c, sim):
        read, failures = c._readers["el"], [scan.ProtocolError("garbled")]

        async def garbled():
            if failures and engine._task and not c.snapshot()["moving"]["el"]:
                raise failures.pop()
            return await read()
        c._readers["el"] = garbled
        id = await engine.begin(ScanSpec(**SMALL, el_step=8))
        assert (await ended(engine, id))["state"] == "done" and not failures
        assert sim.log.count("elangle 31") == 2
    run(scenario, tmp_path)


def test_subscribers_can_rebuild_the_scan(tmp_path):
    async def scenario(engine, c, sim):
        points, states = [], []

        async def follow():
            async for update in engine.subscribe():
                if update["type"] == "points":
                    points[update["first"]:] = update["points"]
                elif update["progress"]:
                    states.append(update["progress"])
        follower = asyncio.create_task(follow())
        id = await engine.begin(ScanSpec(**SMALL, el_step=4))
        await ended(engine, id)
        await engine.close()
        await follower
        assert points == load_points(engine.points_path(id))
        percents = [state["percent"] for state in states]
        assert percents == sorted(percents) and percents[-1] == 100
        assert len(set(percents)) > 5
        json.dumps(states, allow_nan=False)
    run(scenario, tmp_path)


def test_a_scan_with_the_lnb_off_is_refused(tmp_path):
    async def scenario(engine, controller, sim):
        await controller.set_lnb(0, False)
        with raises(NotPossible, match="LNB is off"):
            await engine.begin(ScanSpec(**SMALL))
        assert not engine.list()
        await controller.set_lnb(18, False)
        await engine.begin(ScanSpec(**SMALL))
        await engine.cancel()
    run(scenario, tmp_path)


@pytest.mark.parametrize("stopped", [False, True])
def test_a_scan_waits_for_the_last_one_to_be_saved_unless_stopped(tmp_path, stopped):
    async def scenario(engine, controller, sim):
        saving, go_on = asyncio.Event(), asyncio.Event()
        in_thread = scan._in_thread

        async def slowly(function, *args):
            if function == engine._save_rest:
                saving.set()
                await go_on.wait()
            return await in_thread(function, *args)
        with mock.patch.object(scan, "_in_thread", slowly):
            first = await engine.begin(ScanSpec(**SMALL | {"el_max": 31}))
            await saving.wait()
            await until(lambda: controller.snapshot()["state"] == "idle")
            second = asyncio.create_task(engine.begin(ScanSpec(**SMALL)))
            await asyncio.sleep(0.05)
            assert not second.done()
            if stopped:
                await controller.stop()
            go_on.set()
            if stopped:
                with raises(Stopped):
                    await second
                assert [meta["id"] for meta in engine.list()] == [first]
                assert controller.snapshot()["owner"] is None
            else:
                assert engine.meta(await second)["state"] == "running"
    run(scenario, tmp_path)


def test_cancel_and_delete(tmp_path):
    async def scenario(engine, c, sim):
        id = await engine.begin(ScanSpec(**SMALL))
        await engine.cancel()  # before its first step
        assert engine.meta(id)["state"] == "cancelled"
        with raises(NotPossible):
            await engine.resume(id)
        await engine.delete(id)
        assert engine.list() == [] and engine.progress() is None
        assert list((tmp_path / "scans").iterdir()) == []
    run(scenario, tmp_path)


def test_invalid_ids_are_refused(tmp_path):
    async def scenario(engine, c, sim):
        for id in ("", ".", "..", "../..", "20261222-120000-abcd", "/etc", None, 5, []):
            for access in (engine.meta, engine.points_path):
                with raises(UnknownScan):
                    access(id)
            for change in (engine.delete, engine.resume):
                with raises(UnknownScan):
                    await change(id)
    run(scenario, tmp_path)


def test_specifications_are_checked():
    config = Config()
    full = ScanSpec.from_dict({}, config)
    assert (full.az_min, full.az_max, full.el_min, full.el_max) == (5, 355, 17, 44)
    assert 600 < estimate(full) < 1800
    for wrong in ({"az_max": 356}, {"el_min": 16}):
        with raises(OutOfLimits):
            ScanSpec.from_dict(wrong, config)
    for wrong in ({"az_min": 200, "az_max": 100}, {"az_min": "5"}, {"el_step": 0},
                  {"el_step": 1.5}, {"mode": "slow"}, {"mode": "precise", "samples": 0},
                  {"az_max": float("nan")}, {"az_min": True}, {"path": "x"}, []):
        with raises(ValueError):
            ScanSpec.from_dict(wrong, config)


def test_a_damaged_points_file_is_read_as_far_as_possible(tmp_path):
    path = tmp_path / "points.csv"
    path.write_text(scan.HEADER + "0,1.5,100.0,30.1,2100\nrubbish\n0,2.5,101.0,30.1,21")
    assert load_points(path) == [[0, 1.5, 100.0, 30.1, 2100.0]]
