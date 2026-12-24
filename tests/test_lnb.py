"""LNB and receiver settings from the reference transponder of a satellite."""
import json

import pytest

from vuqube import satscan
from vuqube.lnb import setup_for, tune_arguments


def transponder(mhz, pol, rate=22000, standard="DVB-S2"):
    return {"mhz": mhz, "pol": pol, "symbol_rate": rate, "standard": standard}


@pytest.mark.parametrize("lnb_type, given, expected", [
    ("universal", transponder(11493.75, "H"), (1744, 22000, 3, 0)),
    ("universal", transponder(11699, "V"), (1949, 22000, 3, 1)),
    ("universal", transponder(11700, "H"), (1100, 22000, 3, 2)),
    ("universal", transponder(12750, "V", 27500, "DVB-S"), (2150, 27500, 2, 3)),
    ("us_circular", transponder(12224, "R", 20000, "DSS"), (974, 20000, 6, 1)),
    ("us_circular", transponder(12700, "L", 20000, "DSS"), (1450, 20000, 6, 0)),
])
def test_settings_for_each_lnb_and_band(lnb_type, given, expected):
    assert tune_arguments(setup_for("x", given, lnb_type)) == expected


def test_the_text_names_everything():
    assert setup_for("Astra 1", transponder(11493.75, "H"), "universal")["text"] == \
        "Astra 1: 11494 H, 18 V, tone off, receiver at 1744 MHz"


@pytest.mark.parametrize("lnb_type, given, options, volts, tone, note", [
    ("us_circular", transponder(11494, "V"), {}, 13, False, "outside the band"),
    ("universal", None, {}, 18, True, "no reference transponder"),
    ("universal", transponder(11494, "H"), {"tone": True}, 18, True, "cannot reach"),
])
def test_the_receiver_is_not_tuned_without_a_usable_transponder(
        lnb_type, given, options, volts, tone, note):
    setup = setup_for("x", given, lnb_type, **options)
    assert (setup["tuned"], setup["volts"], setup["tone"]) == (False, volts, tone)
    assert note in setup["note"] and note in setup["text"]


@pytest.mark.parametrize("change", [{"mhz": 1744}, {"pol": "X"}, {"symbol_rate": 22000.5},
                                    {"standard": "DVB-T"}, {"standard": []}])
def test_a_list_with_an_invalid_transponder_is_reported(tmp_path, change):
    entry = {"name": "mine", "longitude": 19.2, "transponder": transponder(11494, "H") | change}
    (tmp_path / "satellites.json").write_text(json.dumps({"satellites": [entry]}))
    listed, problem = satscan.load_satellites(tmp_path)
    assert len(listed) > 20 and f"mine: transponder {next(iter(change))}" in problem


def test_the_shipped_transponders_suit_the_default_lnb(tmp_path):
    listed, _ = satscan.load_satellites(tmp_path)
    given = [s for s in listed if "transponder" in s]
    assert len(given) > 10
    assert all(setup_for(s["name"], s["transponder"], "universal")["tuned"] for s in given)
