import asyncio
import json
import math
import random
import sys
import types

import pytest

from vuqube import satscan, simulator
from vuqube.config import Config

LAT, LON = simulator.SITE


def sky(sources, az=(5, 355), el=(17, 44), seed=1):
    """A fast scan of `sources`, each (az, el, amplitude), with noise."""
    noise = random.Random(seed)
    points = []
    for row in range(el[0], el[1] + 1):
        for step in range(int((az[1] - az[0]) / 1.2) + 1):
            a = (az[0] + step * 1.2 + noise.uniform(-0.2, 0.2)) % 360
            level = 2140 + noise.randint(-2, 2)
            for source_az, source_el, amplitude in sources:
                across = ((a - source_az + 180) % 360 - 180) * math.cos(math.radians(row))
                level += amplitude * math.exp(
                    -(across ** 2 + (row - source_el) ** 2) / (2 * 1.3 ** 2))
            points.append((a, row, round(level)))
    return points


def arc_sources(heading, el_offset=0.0, lat=LAT, lon=LON):
    result = []
    for sat_lon, amplitude in simulator.SATELLITES.items():
        az, el = satscan.look_angles(lat, lon, sat_lon)
        result.append(((az - heading) % 360, el + el_offset, amplitude))
    return result


class Scans:
    def __init__(self, path):
        self.path, self.spec = path, None

    def meta(self, scan_id):
        return {}

    def points_path(self, scan_id):
        return self.path

    async def begin(self, spec):
        self.spec = spec
        return "7"


def make(tmp_path, points=(), **changes):
    path = tmp_path / "points.csv"
    path.write_text("row,ts,az,el,rf\n" + "".join(
        f"0,0,{a},{e},{rf}\n" for a, e, rf in points) + "0,0,1", encoding="utf-8")
    config = Config().update({key.replace("__", "."): v for key, v in changes.items()})
    controller = types.SimpleNamespace(_config=config)
    return satscan.SatScan(controller, Scans(path), tmp_path)


SITE = {"site__latitude": LAT, "site__longitude": LON}
ALIGNED = {**SITE, "orientation__heading_offset": 300.0, "orientation__aligned": True}


def test_look_angles():
    assert abs(satscan.look_angles(0, 0, 0)[1] - 90) < 0.01
    az, el = satscan.look_angles(45, 10, 10)
    assert abs(az - 180) < 0.01 and abs(el - 38.2) < 0.2
    # South of the equator the arc is in the north, its east still at 90 deg.
    assert min(satscan.look_angles(-35, 150, 150)[0], 360 - 1e-9) < 0.01
    assert 0 < satscan.look_angles(-35, 150, 170)[0] < 90
    # Across the date line.
    assert satscan.look_angles(40, 179, -179)[0] == pytest.approx(
        satscan.look_angles(40, 0, 2)[0])


def test_arc_matches_the_simulator():
    for peak, sat_lon in zip(simulator.ARC, simulator.SATELLITES):
        az, el = satscan.look_angles(LAT, LON, sat_lon)
        assert (az - simulator.HEADING_OFFSET) % 360 == pytest.approx(peak.az)
        assert el == pytest.approx(peak.el, abs=0.01)
    assert all(el >= 17 for _, _, el in satscan.arc(LAT, LON))


def test_noise_has_no_peaks():
    assert satscan.find_peaks(sky([]), 5) == []
    noise = random.Random(3)
    flat = [(noise.uniform(0, 360), noise.uniform(17, 44), noise.gauss(2000, 6))
            for _ in range(9000)]
    assert satscan.find_peaks(flat, 5) == []


def test_finds_every_source_of_the_arc():
    sources = arc_sources(300)
    peaks = satscan.find_peaks(sky(sources), 5)
    assert len(peaks) == len(sources)
    for az, el, _ in sources:
        assert min(satscan._separation(p.az, p.el, az, el) for p in peaks) < 0.8


def test_peak_across_zero():
    peaks = satscan.find_peaks(sky([(0.2, 30, 300)], az=(340, 380)), 5)
    assert len(peaks) == 1
    assert abs((peaks[0].az - 0.2 + 180) % 360 - 180) < 0.5


@pytest.mark.parametrize("lat, lon, sat_lon", [(LAT, LON, 19.2), (-35.0, 150.0, 156.0)])
def test_recovers_heading_and_elevation(lat, lon, sat_lon):
    az, el = satscan.look_angles(lat, lon, sat_lon)
    points = sky([((az - 37) % 360, el + 2, 300)], el=(17, 50))
    alignment = satscan.align(satscan.find_peaks(points, 5)[0], sat_lon, lat, lon)
    assert abs(alignment.heading_offset - 37) < 1
    assert abs(alignment.el_offset - 2) < 1


def test_candidates_within_a_beam_nearest_first():
    alignment = satscan.Alignment(300.0, 0.0, LAT, LON)
    az, el = satscan.look_angles(LAT, LON, 9.2)
    peak = satscan.Peak((az - 300) % 360, el, 300, 50, 9)
    satellites = [{"name": n, "longitude": v} for n, v in
                  (("ten", 10.0), ("nine", 9.0), ("far", 19.2))]
    found = satscan.match(peak, alignment, satellites)
    assert [c.name for c in found] == ["nine", "ten"]
    assert {c.label for c in found} == {"candidate"}


def test_shipped_list(tmp_path):
    satellites, problem = satscan.load_satellites(tmp_path)
    assert problem is None and len(satellites) > 20
    (tmp_path / "satellites.json").write_text("[]", encoding="utf-8")
    again, problem = satscan.load_satellites(tmp_path)
    assert again == satellites and "not usable" in problem


def test_own_list_replaces_the_shipped_one(tmp_path):
    (tmp_path / "satellites.json").write_text(json.dumps(
        {"satellites": [{"name": "mine", "longitude": 19.2}]}), encoding="utf-8")
    result = make(tmp_path, sky(arc_sources(300)), **ALIGNED).evaluate("1")
    names = [c["name"] for p in result["peaks"] for c in p["candidates"]]
    assert names == ["mine"]


def test_without_site(tmp_path):
    scan = make(tmp_path, sky(arc_sources(300)))
    assert "site" in scan.plan()["problem"]
    result = scan.evaluate("1")
    assert "site" in result["problem"] and result["peaks"]
    assert not any(p["candidates"] for p in result["peaks"])
    with pytest.raises(ValueError, match="site"):
        scan.alignment_from("1", 0, 19.2)


def test_without_alignment_then_align(tmp_path):
    scan = make(tmp_path, sky(arc_sources(37)), **SITE)
    plan = scan.plan()
    assert plan["region"]["az_min"] == 5 and plan["region"]["az_max"] == 355
    assert not plan["within_reach"]
    result = scan.evaluate("1")
    assert "align" in result["problem"] and result["channels"] == "tuner does not respond"
    assert not any(p["candidates"] for p in result["peaks"])
    # The strongest source is that at 13 deg east.
    proposal = scan.alignment_from("1", 0, 13.0)
    assert abs(proposal["heading_offset"] - 37) < 1 and abs(proposal["el_offset"]) < 1
    assert not scan.evaluate("1")["aligned"]  # nothing was saved
    with pytest.raises(ValueError, match="no peak"):
        scan.alignment_from("1", 99, 13.0)


def test_plan_region(tmp_path):
    plan = make(tmp_path, **ALIGNED).plan()
    assert plan["problem"] is None
    assert "Astra 1 (19.2E)" in plan["within_reach"]
    region = plan["region"]
    for az, el, _ in arc_sources(300):
        assert region["az_min"] <= az <= region["az_max"]
        assert region["el_min"] <= el <= region["el_max"]
    assert region["az_max"] - region["az_min"] < 200


def test_plan_when_the_arc_crosses_the_end_of_travel(tmp_path):
    plan = make(tmp_path, **{**ALIGNED, "orientation__heading_offset": 180.0}).plan()
    assert (plan["region"]["az_min"], plan["region"]["az_max"]) == (5, 355)
    assert plan["out_of_reach"]


def test_begin(tmp_path, monkeypatch):
    if "vuqube.scan" not in sys.modules:
        try:
            import vuqube.scan  # noqa: F401
        except ImportError:
            fake = types.ModuleType("vuqube.scan")
            fake.ScanSpec = types.SimpleNamespace
            monkeypatch.setitem(sys.modules, "vuqube.scan", fake)
    scan = make(tmp_path, **ALIGNED)
    assert asyncio.run(scan.begin()) == "7"
    assert scan._scans.spec.el_max == scan.plan()["region"]["el_max"]
    with pytest.raises(ValueError, match="site"):
        asyncio.run(make(tmp_path).begin())
