"""Satellite data from CelesTrak, positions, passes, and following on the simulated dish."""
import asyncio
import csv
import gzip
import io
import itertools
import json
import math
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from vuqube import catalog as catalog_module, tracking
from vuqube.api import ConfigStore, create_app
from vuqube.catalog import Catalog, CatalogError, UnknownSatellite, download, parse
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.driver import Dish
from vuqube.errors import Busy
from vuqube.orientation import Pose, Site
from vuqube.simulator import SimTransport
from vuqube.tracking import Frame, Orbit, Tracker, TrackingError, next_window, passes

TOKEN = "correct-horse-battery"
T0 = 1797897600  # 2026-12-22 00:00 UTC
HEAD = ("OBJECT_NAME,OBJECT_ID,EPOCH,MEAN_MOTION,ECCENTRICITY,INCLINATION,RA_OF_ASC_NODE,"
        "ARG_OF_PERICENTER,MEAN_ANOMALY,EPHEMERIS_TYPE,CLASSIFICATION_TYPE,NORAD_CAT_ID,"
        "ELEMENT_SET_NO,REV_AT_EPOCH,BSTAR,MEAN_MOTION_DOT,MEAN_MOTION_DDOT\r\n")
LOW = ("LOW ONE,1998-067A,2026-12-21T12:00:00.000000,15.49,.0005,51.64,120.0,80.0,30.0,0,U,"
       "25544,999,1,.0002,.0001,0\r\n")
HIGH = ("HIGH ONE,2026-001A,2026-12-21T12:00:00.000000,1.00271,.0002,.05,90.0,10.0,{},0,U,"
        "101750,999,1,0,0,0\r\n")
SITE = {"site.latitude": 45, "site.longitude": 7, "orientation.aligned": True}
FRAME = Frame(45.0, 7.0, 200.0, 0.0, (5, 355, 17, 44))


def orbit(line=LOW):
    return Orbit(parse(HEAD + line)[0])


class Source:
    """Takes the place of the download."""

    def __init__(self, answer=HEAD + LOW):
        self.answer, self.queries = answer, []

    def __call__(self, query, value):
        self.queries.append((query, value))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


# Positions and passes

@pytest.mark.parametrize("line, minutes, az, el, km", [
    # Reference values from Skyfield.
    (LOW, 0, 126.314, -15.138, 4539.8), (LOW, 777, 216.158, -5.387, 3019.6),
    (LOW, 1300, 101.072, -26.672, 6566.5),
    (HIGH.format("0.0"), 400, 355.916, -50.452, 46892.5)])
def test_positions_agree_with_an_independent_program(line, minutes, az, el, km):
    look = orbit(line).look(T0 + minutes * 60, FRAME)
    assert look == pytest.approx((az, el, km), abs=0.1)


def test_passes_and_their_reachable_parts():
    found = list(passes(orbit(), FRAME, T0, T0 + 86400))
    assert len(found) == 6
    assert [len(p["reachable"]) for p in found] == [0, 2, 1, 1, 2, 0]
    for entry in found:
        for start, end in entry["reachable"]:
            for t in (start, (start + end) / 2, end):
                assert FRAME.reaches(orbit().look(t, FRAME))
            assert not FRAME.reaches(orbit().look(start - 1, FRAME))
            assert not FRAME.reaches(orbit().look(end + 1, FRAME))


def test_the_dead_zone_splits_a_pass():
    frame = FRAME._replace(heading_offset=orbit().look(T0 + 23250, FRAME).az)
    parts = [p for p in passes(orbit(), frame, T0 + 22000, T0 + 24000)][0]["reachable"]
    assert len(parts) == 2 and parts[0][1] < T0 + 23250 < parts[1][0]
    edges = [frame.dish(orbit().look(t, frame))[0] for t in (parts[0][1], parts[1][0])]
    assert sorted(edges) == pytest.approx([5, 355], abs=0.2)


def test_a_geostationary_satellite_is_always_there():
    high = orbit(HIGH.format("180.0"))
    found, = passes(high, FRAME, T0, T0 + 86400)
    assert (found["start"], found["end"]) == (T0, T0 + 86400)
    assert next_window(high, FRAME, T0, T0 + 86400) == (T0, T0 + 86400)


# Catalogue

def test_nothing_is_asked_twice_within_two_hours(tmp_path):
    source, clock = Source(), SimpleNamespace(t=T0)

    def catalog():  # each a restart of the service
        return Catalog(tmp_path, source, lambda: clock.t)
    records, origin, message = catalog().search(" low  one")
    assert origin == "celestrak" and message is None
    assert records[0]["NORAD_CAT_ID"] == "25544"
    assert source.queries == [("NAME", "LOW ONE")]
    clock.t += 7100
    assert catalog().search("Low One")[1] == "cache"
    assert catalog().search("25544")[1] == "cache"  # known from the other search
    assert catalog().elements(25544)[0]["OBJECT_NAME"] == "LOW ONE"
    assert len(source.queries) == 1
    clock.t += 200
    assert catalog().search("low one")[1] == "celestrak"


def test_a_failure_stops_all_requests_for_longer_each_time(tmp_path):
    source, clock = Source(), SimpleNamespace(t=T0)
    catalog = Catalog(tmp_path, source, lambda: clock.t)
    catalog.group("stations")
    clock.t += 3 * 86400
    source.answer = CatalogError("refused", 7200)
    records, origin, message = catalog.group("stations")
    assert len(records) == 1 and origin == "cache" and "3 days" in message
    assert catalog.search("other")[0] == []
    assert len(source.queries) == 2
    clock.t += 7300
    catalog.search("other")
    clock.t += 7300
    Catalog(tmp_path, source, lambda: clock.t).search("another")
    assert len(source.queries) == 3
    source.answer = HEAD + LOW
    clock.t += 7300
    assert catalog.search("low one")[1] == "celestrak"


@pytest.mark.parametrize("answer", [
    "<html>busy</html>", HEAD, HEAD + LOW.replace("15.49", "nan"),
    HEAD + LOW.replace("25544", "../../x"), HEAD + LOW.replace("2026-12-21", "never"), "\0"])
def test_malformed_answers_are_refused(answer):
    with pytest.raises(CatalogError):
        parse(answer)


def test_no_data_is_an_answer_too(tmp_path):
    catalog = Catalog(tmp_path, Source("No GP data found"), lambda: T0)
    assert catalog.search("nonsense") == ([], "celestrak", None)
    with pytest.raises(UnknownSatellite):
        catalog.elements(99)
    for text in ("ab", "x" * 50, "1234567890", "a\nb;c"):
        with pytest.raises(ValueError):
            catalog.search(text)


def test_the_request_and_its_limits(monkeypatch):
    sent = []

    class Connection:
        status, body = 200, gzip.compress((HEAD + LOW).encode())

        def __init__(self, host, timeout):
            sent.append(host)

        def request(self, method, path, headers):
            sent.append(path)

        def getresponse(self):
            stream = io.BytesIO(self.body)
            return SimpleNamespace(status=self.status, read1=stream.read1,
                                   getheader=lambda name, default: "gzip")

        def close(self):
            pass
    monkeypatch.setattr(catalog_module.http.client, "HTTPSConnection", Connection)
    assert parse(download("NAME", "A&FORMAT=TLE"))
    assert sent == ["celestrak.org",
                    "/NORAD/elements/gp.php?NAME=A%26FORMAT%3DTLE&FORMAT=csv"]
    Connection.body = gzip.compress(bytes(50_000_000))
    with pytest.raises(CatalogError, match="too much"):
        download("NAME", "A")
    Connection.status, Connection.body = 301, gzip.compress(b"moved")
    with pytest.raises(CatalogError, match="301"):
        download("NAME", "A")


# On the simulated dish

def run(scenario, tmp_path, at=0, source=None, changes=None, speed=20):
    """`scenario(ask, tracker, controller)`, with a clock that begins `at` s after T0."""
    async def main():
        config = Config().update({"access.token": TOKEN} | SITE
                                 | {"orientation.heading_offset": 200} | (changes or {}))
        transport = SimTransport(speed=speed)
        controller = Controller(Dish(transport), config, tmp_path)
        await controller.start()
        while controller.snapshot()["state"] != "idle" \
                or not controller.snapshot()["el"]["available"]:
            await asyncio.sleep(0.01)
        begun = transport.now()

        def now():
            return T0 + at + transport.now() - begun
        tracker = Tracker(controller, tmp_path, Catalog(tmp_path, source or Source(), now),
                          now, lambda: None)
        app = create_app(controller, ConfigStore(config, tmp_path / "config.json"),
                         tracker=tracker)
        try:
            async with TestClient(TestServer(app),
                                  headers={"Authorization": f"Bearer {TOKEN}"}) as client:
                async def ask(method, path, status=200, body=None):
                    options = {} if method == "GET" else {"json": body or {}}
                    async with client.request(method, "/api/track/" + path,
                                              **options) as response:
                        assert response.status == status, await response.text()
                        return await response.json()
                async with asyncio.timeout(40):
                    await scenario(ask, tracker, controller)
        finally:
            await tracker.close()
            await controller.close()
    asyncio.run(main())


async def in_state(tracker, *names):
    async for state in tracker.subscribe():
        if state["state"] in names:
            return state


def test_waiting_following_through_the_dead_zone_and_the_end(tmp_path):
    middle = orbit().look(T0 + 23200, FRAME).az

    async def scenario(ask, tracker, controller):
        await tracker.start(25544)
        state = tracker.state()
        assert state["state"] == "slewing" and state["next_start"] > T0 + 23100
        assert controller.snapshot()["owner"] == "tracking"
        await in_state(tracker, "waiting")
        # The dish is there already, and free.
        values, start = controller.snapshot(), orbit().look(state["next_start"], FRAME)
        expected = (start.az - round(middle, 1)) % 360
        assert abs(values["az"]["value"] - expected) < 1.5
        assert abs(values["el"]["value"] - start.el) < 1.5
        assert values["owner"] is None and values["state"] == "idle"
        seen, errors = [], []
        async for state in tracker.subscribe():
            if state["state"] not in seen[-1:]:
                seen.append(state["state"])
            if state["state"] == "tracking" and state["error_deg"] is not None:
                errors.append(state["error_deg"])
            if state["state"] in ("ended", "failed"):
                break
        assert seen == ["waiting", "slewing", "tracking", "out_of_reach", "slewing",
                        "tracking", "ended"] or \
            seen == ["waiting", "slewing", "tracking", "out_of_reach", "tracking", "ended"]
        assert len(errors) > 10 and sorted(errors)[len(errors) // 2] < 2
        assert controller.snapshot()["owner"] is None
        assert controller.snapshot()["fault"] is None
    run(scenario, tmp_path, at=23080, changes={"orientation.heading_offset": round(middle, 1),
                                               "limits.el_min": 22})


def test_stop_ends_tracking_and_waiting(tmp_path):
    async def scenario(ask, tracker, controller):
        await tracker.start(25544)
        await in_state(tracker, "tracking")
        assert controller.snapshot()["owner"] == "tracking"
        with pytest.raises(Busy):
            await tracker.start(25544)
        await controller.stop()
        assert (await in_state(tracker, "ended", "failed"))["state"] == "ended"
        while controller.snapshot()["notice"] or controller.snapshot()["state"] != "idle":
            await asyncio.sleep(0.005)
        tracker._now = lambda: T0  # hours before the next one
        await tracker.start(25544)
        await in_state(tracker, "waiting")
        await controller.stop()
        assert (await in_state(tracker, "ended", "failed"))["state"] == "failed"
        assert controller.snapshot()["owner"] is None
    run(scenario, tmp_path, at=23200)


def commands(tmp_path, line, heading_offset, place, sites, begin=0.0, seconds=math.inf):
    """What the tracking loop sends on a virtual clock, as (time, axis, deg). The dish starts
    at `place`; the position by satellite navigation goes round `sites`, one every 5 s."""
    found, now = orbit(line), [0.0]
    frame = Frame(*sites[0], heading_offset, 0.0, (5, 355, 17, 44))
    window = next_window(found, frame, T0, T0 + 86400)
    now[0] = start = window[0] + begin
    end = min(window[1], start + seconds)
    at, sent = dict(place), []

    async def sleep(seconds):
        now[0] += seconds

    async def goto(**move):
        now[0] += 0.05
        at.update(move)
        sent.extend((now[0], axis, deg) for axis, deg in move.items())
        return move

    async def read():
        now[0] += 0.05
    controller = SimpleNamespace(
        _config=Config(), _transport=SimpleNamespace(sleep=sleep),
        events=SimpleNamespace(add=lambda *_: None),
        snapshot=lambda: {axis: {"value": deg, "available": True, "ts": now[0]}
                          for axis, deg in at.items()} | {"moving": {"az": False, "el": False}})
    orientation = SimpleNamespace(
        moves=0, pointing=lambda: Pose(heading_offset, 0.0),
        site=lambda: Site(*sites[int((now[0] - start) / 5) % len(sites)], "gnss"))
    tracker = Tracker(controller, tmp_path, object(), lambda: now[0], lambda: None, orientation)
    tracker._lease = SimpleNamespace(check=lambda: None, goto=goto, read_rf=read, read_az=read,
                                     read_el=read)

    async def follow():
        tracker._window, tracked = (window[0], end), False
        while now[0] < end:
            await tracker._track(found, tracker._frame(), tracked)
            tracked = True
    asyncio.run(follow())
    return sent, found, frame


def test_no_step_leads_back(tmp_path):
    """Also after a long way to the satellite, for which it is aimed further ahead."""
    total = 0
    for heading_offset, begin, az in itertools.product(range(0, 360, 40), (0, 40, 90), (5, 355)):
        sent, found, frame = commands(tmp_path, LOW, heading_offset, {"az": az, "el": 44},
                                      [(45.0, 7.0)], begin, 60)
        total += len(sent)
        for index, axis in enumerate(("az", "el")):
            steps = [(t, deg) for t, name, deg in sent if name == axis]
            for (_, before), (t, after) in zip(steps, steps[1:]):
                way = [frame.dish(found.look(t + s, frame))[index] for s in (-3, 0, 3, 6, 12)]
                if way == sorted(way):
                    assert after > before
                elif way == sorted(way, reverse=True):
                    assert after < before
    assert total > 500


def test_a_jumping_position_does_not_move_the_dish(tmp_path):
    for tenth in range(10):  # wherever the target lies between two whole degrees
        sent, *_ = commands(tmp_path, HIGH.format("180.0"), 200 + tenth / 10,
                            {"az": 30, "el": 30}, [(45.0, 7.0), (45.03, 7.07)], seconds=300)
        assert len(sent) == 2


def test_elevation_that_always_ends_low_does_not_end_tracking(tmp_path):
    async def scenario(ask, tracker, controller):
        sim = controller._transport
        real = sim._do_elangle

        def low(words, start):
            reply = real(words, start)
            sim._el.target = max(int(words[1]) - 2.2, 14.7)
            return reply
        sim._do_elangle = low
        await tracker.start(25544)
        states, reported = set(), False
        async for state in tracker.subscribe():
            states.add(state["state"])
            reported = reported or bool(controller.snapshot()["off_target"])
            assert controller.snapshot()["fault"] is None
            if state["state"] in ("ended", "failed"):
                break
        assert "tracking" in states and state["state"] == "ended", state["message"]
        assert reported
    run(scenario, tmp_path, at=23200)


def test_a_stop_on_the_way_to_the_start_ends_tracking(tmp_path):
    async def scenario(ask, tracker, controller):
        await tracker.start(25544)
        while not any(controller.snapshot()["moving"].values()):
            await asyncio.sleep(0.005)
        await controller.stop()
        assert (await in_state(tracker, "waiting", "ended", "failed"))["state"] == "ended"
        assert controller.snapshot()["owner"] is None
    run(scenario, tmp_path, speed=5)


def test_a_stop_during_a_calculation_ends_the_wait(tmp_path, monkeypatch):
    async def scenario(ask, tracker, controller):
        clock = [T0]
        tracker._now = lambda: clock[0]
        await tracker.start(25544)
        await in_state(tracker, "waiting")
        targets = controller.snapshot()["targets"]
        calculate = tracking.in_thread

        async def stopped_meanwhile(function, *args):
            result = await calculate(function, *args)
            await controller.stop()
            clock[0] = T0 + 23200  # the satellite is within reach by now
            return result
        monkeypatch.setattr(tracking, "in_thread", stopped_meanwhile)
        controller.configure(controller._config.update({"limits.el_max": 43}))
        assert "stop" in (await in_state(tracker, "ended", "failed"))["message"]
        assert controller.snapshot()["owner"] is None
        assert controller.snapshot()["targets"] == targets
    run(scenario, tmp_path)


def test_a_dish_in_use_is_left_alone(tmp_path):
    async def scenario(ask, tracker, controller):
        with controller.acquire("scan"):
            answer = await ask("POST", "start", 409, {"id": 25544})
            assert answer["error"] == "busy" and "scan" in answer["message"]
            assert tracker.state()["state"] == "idle"
        tracker._now = lambda: clock[0]
        clock = [T0 + 23000]
        await tracker.start(25544)
        await in_state(tracker, "waiting")
        with controller.acquire("scan"):
            clock[0] += 130
            state = await in_state(tracker, "failed")
            assert "scan" in state["message"]
            assert controller.snapshot()["owner"] == "scan"
    run(scenario, tmp_path, at=23200)


def test_the_routes(tmp_path):
    async def scenario(ask, tracker, controller):
        found = await ask("GET", "search?q=low")
        assert found["results"] == [{"id": 25544, "name": "LOW ONE",
                                     "epoch": "2026-12-21T12:00:00.000000Z"}]
        await ask("GET", "search?q=a", 400)
        assert len((await ask("GET", "groups"))["groups"]) == 5
        assert (await ask("GET", "groups/weather"))["results"]
        await ask("GET", "groups/active", 404)
        answer = await ask("GET", "passes/25544?hours=24")
        assert answer["problem"] is None and len(answer["passes"]) == 6
        assert answer["now"]["within_reach"] is False
        assert len(answer["passes"][0]["path"][0]) == 5
        await ask("GET", "passes/25544?hours=1000", 400)
        await ask("GET", "passes/25544?hours=0000000019999999", 400)
        await ask("GET", "passes/" + "1" * 5000, 400)
        await ask("GET", "passes/7", 404)
        await ask("POST", "start", 400, {"id": "25544"})
        await ask("POST", "start", 200, {"id": 25544})
        assert (await ask("GET", "state"))["state"] == "slewing"
        await ask("POST", "stop")
        assert (await ask("GET", "state"))["state"] == "idle"
    run(scenario, tmp_path)


def test_what_is_missing_is_named_and_nothing_moves(tmp_path):
    async def scenario(ask, tracker, controller):
        answer = await ask("GET", "passes/25544")
        assert "aligned" in answer["problem"] and answer["passes"][0]["path"][0][3] is None
        assert "aligned" in (await ask("POST", "start", 409, {"id": 25544}))["message"]
        tracker._now = lambda: T0 + 31 * 86400
        assert "too old" in (await ask("GET", "passes/25544"))["problem"]
        tracker._now = lambda: T0 + 9 * 86400
        assert "may be off" in (await ask("GET", "passes/25544"))["message"]
        assert controller.snapshot()["targets"] == {"az": None, "el": None}
    run(scenario, tmp_path, changes={"orientation.aligned": False})
