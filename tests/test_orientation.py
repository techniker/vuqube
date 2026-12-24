"""The orientation from the motion sensor, on the simulated dish with a simulated sensor."""
import asyncio
import dataclasses
import datetime
import math
import random
from types import SimpleNamespace
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pytest import approx, raises

from vuqube import orientation as module, simulator, stopping
from vuqube.api import ConfigStore, create_app
from vuqube.catalog import Catalog
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.declination import declination, field
from vuqube.driver import Dish
from vuqube.errors import LeaseEnded
from vuqube.imu import GnssFix
from vuqube.imu_api import ImuView
from vuqube.imu_sim import SimulatedImu
from vuqube.orientation import NotReady, Orientation, Pose, Reading, fit
from vuqube.satlock import SatLock
from vuqube.satscan import SatScan
from vuqube.scan import ScanEngine
from vuqube.simulator import SimTransport
from vuqube.tracking import Tracker

from test_tracking import HEAD, HIGH, LOW, T0, Source, in_state

TOKEN = "correct-horse-battery"


def difference(a, b):
    return abs((a - b + 180) % 360 - 180)


def distance(pose, truth, az, el):
    """deg on the sky between where two poses look."""
    a, b = pose.to_compass(az, el), truth.to_compass(az, el)
    return math.hypot(difference(a[0], b[0]) * math.cos(math.radians(el)), a[1] - b[1])


def run(scenario, tmp_path, imu=None, source=None, **changes):
    """`scenario(s)` with the parts of the service in `s`. No alignment by hand."""
    async def main():
        config = Config().update({"access.token": TOKEN, "telemetry.idle_hz": 5}
                                 | {k.replace("__", "."): v for k, v in changes.items()})
        sim = SimTransport(speed=20)
        controller = Controller(Dish(sim), config, tmp_path)
        sensor = SimulatedImu(config, dish=sim, **(imu or {}))
        orientation = controller.orientation = Orientation(controller, sensor)
        orientation.samples = 3
        scans = ScanEngine(controller, tmp_path)
        tv = SatLock(controller, scans, SatScan(controller, scans, tmp_path, orientation),
                     tmp_path)
        begun = sim.now()

        def now():
            return T0 + sim.now() - begun
        tracker = Tracker(controller, tmp_path, Catalog(tmp_path, source or Source(), now), now,
                          lambda: None, orientation)
        view = ImuView(controller, orientation, tmp_path, tv, tracker)
        store = ConfigStore(config, tmp_path / "config.json")
        app = create_app(controller, store, scans, satlock=tv, tracker=tracker, imu_view=view)
        store.listeners.append(sensor.configure)
        await controller.start()
        await sensor.start()
        await orientation.start()
        await scans.start()
        try:
            async with TestClient(TestServer(app),
                                  headers={"Authorization": f"Bearer {TOKEN}"}) as client:
                async with asyncio.timeout(50):
                    await until(lambda: controller.snapshot()["state"] == "idle"
                                and controller.snapshot()["el"]["available"]
                                and controller.snapshot()["lnb_volts"]["available"]
                                and (sensor.site is None or orientation._place)
                                and (sensor.sample or not config.get("imu.enabled")))
                    await scenario(SimpleNamespace(
                        controller=controller, sim=sim, imu=sensor, tv=tv, tracker=tracker,
                        orientation=orientation, view=view, client=client, store=store))
        finally:
            await tracker.close()
            await tv.close()
            await scans.close()
            await orientation.close()
            await sensor.close()
            await controller.close()
            assert asyncio.all_tasks() == {asyncio.current_task()}
    limits = {axis: 4 * limit for axis, limit in stopping._PROMPT.items()}
    with mock.patch.object(stopping, "_PROMPT", limits), \
            mock.patch.object(module, "_FIRST_FIXES", 1):
        asyncio.run(main())


async def until(condition):
    while not condition():
        await asyncio.sleep(0.01)


async def run_ended(s):
    await until(lambda: s.orientation.run["state"] in ("done", "failed"))
    return s.orientation.run


# The mathematics

@pytest.mark.parametrize("place", ["reflector", "turntable"])
@pytest.mark.parametrize("reference", ["base", "gravity"])
def test_a_run_recovers_how_the_unit_stands(place, reference):
    """Also with an oval field, a strong disturbance and a tilt of 6 deg."""
    dish = SimpleNamespace(position=(0, 30))
    imu = SimulatedImu(Config().update({"imu.place": place}), dish=dish, heading_offset=212,
                       el_offset=1.5, tilt=6, tilt_az=75, hard_iron=(0.3, -0.25, 0.1))
    truth = Pose(212, 1.5, 6, 75, reference)
    readings = []
    for az in range(22, 360, 45):
        dish.position = az, 30
        if reference == "gravity":  # the dish corrects the tilt by itself
            level = Pose(212, 0, 6, 75, "gravity")
            place_az, el = level.to_compass(az, 28.5)
            dish.position = az, level._replace(el_reference="base").to_dish(place_az, el)[1] + 1.5
        sample = imu.measure()
        mag = sample.mag[0], sample.mag[1] * 1.1, sample.mag[2]
        readings.append(Reading(az, 30, sample.acc, mag))
    today = datetime.date.today()
    north, east, down = field(*simulator.SITE, today)
    found = fit(readings, place == "reflector", 1.5,
                math.degrees(math.atan2(down, math.hypot(north, east))))
    pose = found.pose.turned(declination(*simulator.SITE, today))
    assert difference(pose.heading_offset, 212) < 2.5
    assert pose.tilt == approx(6, abs=0.2) and difference(pose.tilt_az, 75) < 3
    assert pose.el_offset == approx(1.5, abs=0.3)
    assert found.accuracy > difference(pose.heading_offset, 212)
    if place == "reflector":
        assert pose.el_reference == reference
        assert max(distance(pose, truth, az, 35) for az in range(5, 356, 50)) < 2.5


def test_pointing_on_a_tilted_base_is_reversible():
    for reference in ("gravity", "base"):
        pose = Pose(212, 1.5, 6, 75, reference)
        for az in range(0, 360, 30):
            back = pose.to_dish(*pose.to_compass(az, 40))
            assert difference(back[0], az) < 1e-6 and back[1] == approx(40)
    # Leaning north by 6 deg, the dish looking north sees 6 deg less.
    leaning = Pose(0, 0, 6, 0, "base")
    assert leaning.to_compass(0, 30) == approx((0, 24))
    assert leaning.to_compass(180, 30) == approx((180, 36))
    assert leaning._replace(el_reference="gravity").to_compass(180, 30) == approx((180, 30))


def test_a_field_that_changes_during_the_run_is_refused():
    readings = [Reading(az, 30, (0, 0, 9.8), (
        0.4 * math.cos(math.radians(az)) + (0.3 if az > 180 else 0),
        -0.4 * math.sin(math.radians(az)), -0.9)) for az in range(22, 360, 45)]
    with raises(NotReady, match="do not fit"):
        fit(readings, False)


# Watching the unit

class Stand:
    """A unit with a sensor that is read without waiting. No dish, only its angles."""

    def __init__(self, place="reflector", **settings):
        self.now, self.moving, self.angles, self.events = 1000.0, False, [82, 32], []
        config = Config().update({"imu.place": place})
        controller = SimpleNamespace(
            _config=config, _transport=SimpleNamespace(now=lambda: self.now), _connection=1,
            _stopping=SimpleNamespace(task=None), _pending=0, _moving=lambda: self.moving,
            snapshot_angles=lambda: dict(zip(("az", "el"), self.angles)),
            events=SimpleNamespace(add=lambda kind, text: self.events.append(text)))
        self.imu = SimulatedImu(config, dish=SimpleNamespace(position=self.angles), **settings)
        self.imu.sample = self.imu.measure()
        self.orientation = Orientation(controller, self.imu, lambda: self.now)
        readings = []
        for az in range(22, 360, 45):
            self.angles[0] = az
            sample = self.imu.measure()
            readings.append(Reading(az, 32, sample.acc, sample.mag))
        self.angles[0] = 82
        sample = self.imu.measure()
        found = self.orientation._stand(sample.acc, sample.mag) if place == "base" \
            else fit(readings, place == "reflector")
        self.orientation._run = module._Run(found, self.orientation._mounting(), self.now, 32)

    def watch(self, seconds, turning=0.0):
        """Turn the unit clockwise by `turning` deg/s meanwhile."""
        noise = random.Random(1)
        for _ in range(round(seconds * 10)):
            self.now += 0.1
            self.imu.heading_offset += turning / 10
            sample = dataclasses.replace(self.imu.measure(), ts=self.now,
                                         gyr=tuple(
                                             noise.gauss(value, 0.4) for value in
                                             (-0.73, 0.23, 1.65 - turning)))  # as measured
            self.orientation._note(sample)
        return self.orientation.moves


def test_a_slow_turn_is_noticed_and_rest_is_not():
    s = Stand()
    assert s.watch(300) == 0
    assert s.watch(40, 0.8) >= 1 and s.orientation.pointing() is None


def test_a_sensor_on_the_base_notices_a_turn_while_the_dish_moves():
    s = Stand("base", tilt=2, tilt_az=40)
    s.watch(5)
    s.moving = True
    assert s.watch(10) == 0
    assert s.watch(5, 18) >= 1
    # Also when nothing was read meanwhile.
    s = Stand("base")
    s.imu.heading_offset += 90
    assert s.watch(5) == 1


def test_a_move_of_the_dish_while_the_sensor_was_silent_is_its_own():
    s = Stand()
    s.watch(5)
    s.angles[0] = 200
    s.now += 30
    assert s.watch(10) == 0 and s.orientation.pointing()
    s.angles[0] = 100
    s.imu.heading_offset += 40
    s.now += 30
    assert s.watch(10) == 1


def test_the_position_follows_the_unit_to_another_place():
    s = Stand()
    s.orientation._run = None

    def fixes(count, lat):
        for _ in range(count):
            s.now += 1
            s.orientation._note_fix(GnssFix(s.now, "3d", lat, 10.0, hacc=3.0))
    fixes(20, 50.0)
    assert s.orientation.state()["site"] == {"lat": 50.0, "lon": 10.0, "source": "gnss",
                                             "age": 0.0, "note": None}
    s.now += 600
    assert "10 min" in s.orientation.state()["site"]["note"]
    s.orientation._unit_moved()
    assert "before the unit was moved" in s.orientation.state()["orientation"]["problem"]
    fixes(module._FIRST_FIXES, 51.0)
    site = s.orientation.state()["site"]
    assert site["lat"] == 51.0 and site["note"] is None


def test_a_refinement_counts_once_and_for_its_own_pose():
    s = Stand()
    orientation, pose = s.orientation, s.orientation.pointing()
    orientation.note_lock("One", pose, (104, 30), (100, 31))
    assert orientation.offer()["heading_offset"] == approx((pose.heading_offset + 4) % 360)
    orientation.refine()
    assert difference(orientation.pointing().heading_offset, pose.heading_offset + 4) < 0.02
    orientation.note_lock("Two", pose, (104, 30), (100, 31))  # looked for with the old one
    assert orientation.offer() is None
    with raises(NotReady, match="nothing to refine"):
        orientation.refine()
    orientation.note_lock("Three", orientation.pointing(), (101, 30), (100, 30))
    assert orientation.offer()["difference"] == 1
    orientation.drop_offer()
    assert orientation.offer() is None


# On the simulated dish

def test_an_orientation_run(tmp_path):
    async def scenario(s):
        await asyncio.sleep(1)
        assert s.sim.position[0] == approx(82) and not s.controller.snapshot()["targets"]["az"]
        before = s.view.state()
        assert before["orientation"]["quality"] == "live"
        assert before["site"]["source"] == "gnss"
        assert "orientation run" in before["orientation"]["problem"]
        async with s.client.ws_connect("/api/ws") as ws:
            await ws.send_json({"type": "subscribe", "imu": True})
            await s.client.post("/api/imu/calibrate", json={})
            assert s.controller.snapshot()["owner"] == "orientation run"
            while (message := await ws.receive_json())["type"] != "imu":
                pass
            assert message["data"].keys() == before.keys()
        assert (await run_ended(s))["state"] == "done", s.orientation.run
        pose, quality = s.orientation.best()
        assert quality == "calibrated"
        truth = Pose(140, 1, 3, 200, "base")
        errors = [distance(pose, truth, az, 32) for az in range(5, 356, 25)]
        print("pose", pose, "largest error", max(errors))
        assert max(errors) < 1.5
        assert pose.tilt == approx(3, abs=0.3) and pose.el_reference == "base"
        assert s.controller.snapshot()["owner"] is None and s.orientation.moves == 0
        assert not s.store.config.get("orientation.aligned")
        # It counts only as long as the sensor sits as it did.
        await s.store.apply({"imu.mount_yaw": 90})
        assert s.orientation.pointing() is None
        await s.store.apply({"imu.mount_yaw": 0, "orientation.source": "manual"})
        assert "Not aligned" in s.orientation.problem()
        async with s.client.post("/api/imu/calibrate", json={}) as answer:
            assert answer.status == 409 and "by hand" in (await answer.json())["message"]
    run(scenario, tmp_path, dict(heading_offset=140, el_offset=1, tilt=3, tilt_az=200,
                                 hard_iron=(0.15, -0.1, 0.05)))


def test_a_full_calibration_and_a_restart(tmp_path):
    unit = dict(heading_offset=140, el_offset=1, el_slope=0.14, hard_iron=(0.1, -0.12, 0.15))
    mounted = dict(imu__mount_yaw=90, imu__mount_roll=-38.4)
    kept = tmp_path / "orientation.json"

    async def scenario(s):
        s.orientation._path = kept
        async with s.client.post("/api/imu/calibration", json={}) as answer:
            assert answer.status == 200
        assert (await run_ended(s))["state"] == "done", s.orientation.run
        found = s.view.state()["calibration"]
        assert found["iron"] == approx(unit["hard_iron"], abs=0.01)
        assert found["after"] < 1 < 10 < found["before"]
        assert found["el_slope"] == approx(0.14, abs=0.02)
        for el in (18, 42):  # one run is right at all elevations, and so is the compass
            az, dish_el = s.orientation.pointing().to_dish(220, el)
            assert difference(az, 80) < 1 and dish_el == approx(el + 1 + 0.14 * (el - 30), abs=0.4)
            await s.controller.goto(az=100, el=el)
            await until(lambda: s.controller.snapshot()["state"] == "idle")
            await asyncio.sleep(0.5)
            assert difference(s.orientation.readings()["true_heading"], 240) < 2
    run(scenario, tmp_path, unit, **mounted)

    def restarted(turned):
        async def scenario(s):
            s.orientation._path = kept
            s.orientation._load()
            await until(lambda: s.orientation._kept is None)
            pose = s.orientation.pointing()
            assert (pose is None) == bool(turned)
            if pose:
                assert difference(pose.heading_offset, 140) < 1
                assert "before the restart" in s.orientation.state()["orientation"]["problem"]
        run(scenario, tmp_path, unit | dict(heading_offset=140 + turned), **mounted)
    restarted(0)
    restarted(25)


def test_a_stop_ends_a_run_for_good(tmp_path):
    async def scenario(s):
        s.orientation.start_run()
        await until(lambda: s.orientation.run["step"] >= 2)
        await s.controller.stop()
        ended = await run_ended(s)
        assert ended["state"] == "failed" and "ended" in ended["message"]
        await until(lambda: s.controller.snapshot()["state"] == "idle")
        place = s.sim.position
        await asyncio.sleep(1)
        assert s.sim.position == approx(place, abs=0.1)
        assert s.orientation.pointing() is None and s.controller.snapshot()["owner"] is None
        # Cancelling lets the move end.
        s.orientation.start_run()
        await until(lambda: s.orientation.run["step"] >= 2)
        s.orientation.cancel()
        assert "cancelled" in (await run_ended(s))["message"]
    run(scenario, tmp_path)


def test_a_lock_without_any_alignment_and_its_refinement(tmp_path):
    async def scenario(s):
        shown = s.tv.satellites()
        assert shown["problem"] is None
        await s.tv.lock(19.2)
        assert s.controller.snapshot()["owner"] == "orientation run"
        await until(lambda: s.tv.state()["state"] in ("locked", "failed"))
        assert s.tv.state()["state"] == "locked", s.tv.state()
        source = dict(zip(simulator.SATELLITES, simulator.ARC))[19.2]
        assert s.sim.position == approx((source.az, source.el), abs=1.6)
        offer = s.orientation.offer()
        assert difference(offer["heading_offset"], simulator.HEADING_OFFSET) < 1
        async with s.client.post("/api/imu/refine", json={}) as answer:
            assert answer.status == 200
        assert s.orientation.pointing().heading_offset == approx(offer["heading_offset"], abs=.02)
        async with s.client.get("/api/scene") as answer:
            assert (await answer.json())["target"]["kind"] == "tv"
        # Somebody turns the unit: the lock ends, and nothing moves.
        place = s.sim.position
        s.imu.heading_offset += 25
        await until(lambda: s.tv.state()["state"] == "idle")
        assert "moved" in s.tv.state()["message"]
        assert s.orientation.pointing() is None and s.orientation.best()[1] == "live"
        await asyncio.sleep(0.5)
        assert s.sim.position == approx(place, abs=0.3)
    run(scenario, tmp_path)


def test_tracking_says_why_the_run_failed_and_runs_at_the_height_of_the_satellite(
        tmp_path, monkeypatch):
    heights = []

    def failing(readings, *_):
        heights.extend(r.el for r in readings)
        raise NotReady("something magnetic")
    monkeypatch.setattr(module, "fit", failing)

    async def scenario(s):
        now = (await s.tracker.passes(101750))["now"]
        height = min(max(now["el"], 17), 44)
        await s.controller.goto(el=18 if height > 30 else 43)  # far from there
        await until(lambda: s.controller.snapshot()["state"] == "idle")
        await s.tracker.start(101750)
        state = await in_state(s.tracker, "tracking", "failed", "ended")
        assert state["state"] == "failed" and "something magnetic" in state["message"]
        assert heights == approx([height] * 8, abs=4)
    run(scenario, tmp_path, dict(heading_offset=200, site=(45.0, 7.0)),
        Source(HEAD + LOW + HIGH.format("180.0")))


def test_a_stop_during_the_run_of_a_lock(tmp_path):
    async def scenario(s):
        await s.tv.lock(19.2)
        await until(lambda: s.orientation.run["step"] >= 2)
        await s.controller.stop()
        await until(lambda: s.tv.state()["state"] == "failed")
        await asyncio.sleep(0.5)
        assert not s.tv._scans.list() and s.controller.snapshot()["state"] == "idle"
    run(scenario, tmp_path)


def test_tracking_without_any_alignment(tmp_path):
    async def scenario(s):
        async with s.client.get("/api/track/passes/101750") as answer:
            found = await answer.json()
        assert found["problem"] is None and "rough" in found["message"]
        await s.tracker.start(101750)
        assert s.controller.snapshot()["owner"] == "orientation run"
        state = await in_state(s.tracker, "tracking", "failed", "ended")
        assert state["state"] == "tracking", state
        truth = Pose(200, 0, 2, 90, "base")
        await until(lambda: s.tracker.state()["error_deg"] is not None)
        now = s.tracker.state()["now"]
        looks = truth.to_compass(*s.sim.position)
        assert difference(looks[0], now["compass_az"]) < 2.5 and abs(looks[1] - now["el"]) < 1.5
        scene = await s.view.scene()
        assert scene["target"]["kind"] == "track" and len(scene["path"]) == 60
        s.imu.tilt = 8
        assert "moved" in (await in_state(s.tracker, "failed", "ended"))["message"]
        assert s.controller.snapshot()["owner"] is None
    run(scenario, tmp_path, dict(heading_offset=200, tilt=2, tilt_az=90, site=(45.0, 7.0)),
        Source(HEAD + LOW + HIGH.format("180.0")))


def test_a_stop_while_the_pass_is_worked_out_after_the_run(tmp_path):
    async def scenario(s):
        window, stopping_now = s.tracker._first_window, asyncio.Event()

        async def slow(*args):
            stopping_now.set()
            await s.controller.stop()
            return await window(*args)
        with mock.patch.object(s.tracker, "_first_window", slow):
            await s.tracker.start(101750)
            state = await in_state(s.tracker, "tracking", "failed", "ended")
        assert stopping_now.is_set() and state["state"] == "failed"
        assert s.controller.snapshot()["owner"] is None
    run(scenario, tmp_path, dict(heading_offset=200, site=(45.0, 7.0)),
        Source(HEAD + LOW + HIGH.format("180.0")))


def test_the_sources(tmp_path):
    """By hand without a sensor, or when it is told so; the reasons are plain."""
    async def scenario(s):
        orientation = s.orientation
        assert orientation.site() is None and "3D position" in orientation.site_problem()
        with raises(ValueError, match="3D position"):
            await s.tv.lock(19.2)
        aligned = {"site.latitude": 50.0, "site.longitude": 10.0,
                   "orientation.heading_offset": 300.0, "orientation.aligned": True}
        await s.store.apply(aligned)
        assert orientation.site().source == "manual" and orientation.pointing() is None
        await s.store.apply({"imu.auto_calibrate": False})
        assert orientation.pointing() == Pose(300, 0) and not orientation.run_needed()
        await s.store.apply({"imu.auto_calibrate": True, "imu.enabled": False})
        await until(lambda: s.imu.sample is None)
        assert orientation.pointing() == Pose(300, 0) and orientation.best()[1] == "manual"
        with raises(NotReady, match="switched off"):
            orientation.start_run()
        assert {key: s.store.config.get(key) for key in aligned} == aligned
    run(scenario, tmp_path, dict(site=None))


def test_a_sensor_on_the_base_needs_no_move(tmp_path):
    async def scenario(s):
        place = s.sim.position
        s.orientation.start_run()
        assert (await run_ended(s))["state"] == "done"
        pose = s.orientation.pointing()
        assert difference(pose.heading_offset, 77) < 1 and pose.tilt == approx(4, abs=0.2)
        assert difference(pose.tilt_az, 310) < 3 and s.sim.position == place
        level = s.view.placing()["level"]
        assert not level["ok"] and not level["partial"]
    run(scenario, tmp_path, dict(heading_offset=77, tilt=4, tilt_az=310, hard_iron=(0, 0, 0)),
        imu__place="base")


def test_placing_turns_the_dead_zone_away_from_the_target(tmp_path):
    async def scenario(s):
        async with s.client.get("/api/imu/placing?longitude=19.2") as answer:
            found = await answer.json()
        # The dead zone is at compass 168, Astra 1 at 168.
        assert found["ok"] is False and found["quality"] == "live"
        assert abs((found["dead_zone"]["from"] - 163 + 180) % 360 - 180) < 6
        assert [e["reason"] for e in found["satellites"]
                if e["longitude"] == 19.2] == ["dead_zone"]
        assert f"{abs(found['turn']):.0f} deg" in found["message"]
        # Turning clockwise adds to the compass direction of everything on the unit.
        s.imu.heading_offset += found["turn"]
        await until(lambda: s.view.placing(19.2)["ok"])
        await asyncio.sleep(1)
        after = s.view.placing(19.2)
        assert abs(after["turn"]) < 5 and "stands well" in after["message"]
        zero = Pose(s.imu.heading_offset, 0).to_compass(0, 30)[0]
        assert difference(zero, after["target"]["compass_az"]) == approx(180, abs=5)
        assert all(e["ok"] for e in after["satellites"] if e["longitude"] == 19.2)
        s.view._placing = None
        assert s.view.placing()["ok"] and s.view.placing(-120.0)["ok"] is False
        async with s.client.get("/api/imu/placing?longitude=x") as answer:
            assert answer.status == 400
    run(scenario, tmp_path, dict(heading_offset=168, hard_iron=(0.02, 0, 0)))


def test_a_sensor_mounted_sideways_as_on_the_real_dish():
    """Read on the dish at az 321, el 31.1. Its x axis points to the right of the beam."""
    config = Config().update({"imu.mount_yaw": 90, "imu.mount_roll": -38.4})
    turn = module._mounting(*(config.get(f"imu.mount_{k}") for k in ("yaw", "pitch", "roll")))
    up = module._unit(module._apply(turn, (-0.06, -1.25, 9.72)))
    north, west = module._level(module._apply(turn, (-0.190, -0.307, -0.980)), up)
    assert module._sine(up[0]) == approx(31.1, abs=0.1)
    assert -math.degrees(math.atan2(west[0], north[0])) % 360 == approx(155.6, abs=0.5)
    # The views show pitch and roll of the dish, not of the sensor.
    sample = SimpleNamespace(ts=1, acc=(-0.06, -1.25, 9.72), gyr=(1.0, 0.0, 0.0),
                             mag=(-0.190, -0.307, -0.980), filter_heading=245.5)
    shown = Orientation(SimpleNamespace(_config=config), SimpleNamespace(sample=sample)).readings()
    assert (shown["pitch"], shown["roll"]) == approx((31.1, 0.4), abs=0.2)
    assert shown["gyr"] == approx((0, -1, 0), abs=1e-6)  # raising the dish turns it about -y
    assert shown["true_heading"] == shown["heading"]  # without a site
    assert shown["heading"] == approx(155.6, abs=0.5) and shown["filter_heading"] == 155.5
