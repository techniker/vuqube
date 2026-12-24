"""LNB and receiver settings for a satellite, worked out from its reference transponder.

The receiver does not confirm reception, and whether `tune` takes the frequency before or
after the LNB is not verified: it gets the intermediate frequency here.
"""
import math

IF_MIN, IF_MAX = 950, 2150  # MHz, the range the tuner takes
STANDARDS = {"DVB-S": 2, "DVB-S2": 3, "DSS": 6}  # as `tune` numbers them

# Bands as (from MHz, to MHz, local oscillator MHz, tone).
_BANDS = {
    "universal": ((10700, 11700, 9750, False), (11700, 12750, 10600, True)),
    "us_circular": ((12200, 12700, 11250, False),),
}


def check_transponder(entry):
    """The transponder of a list entry; ValueError if it is not usable."""
    if not isinstance(entry, dict):
        raise ValueError("a transponder must be an object")
    mhz, pol = entry.get("mhz"), entry.get("pol")
    rate, standard = entry.get("symbol_rate"), entry.get("standard")
    if type(mhz) not in (int, float) or not 10000 <= mhz <= 13000:
        raise ValueError(f"transponder mhz {mhz!r} is not from 10000 to 13000")
    if pol not in ("H", "V", "L", "R"):
        raise ValueError(f"transponder pol {pol!r} is not H, V, L or R")
    if type(rate) is not int or not 100 <= rate <= 60000:
        raise ValueError(f"transponder symbol_rate {rate!r} is not whole kbit/s "
                         "from 100 to 60000")
    if not isinstance(standard, str) or standard not in STANDARDS:
        raise ValueError(f"transponder standard {standard!r} is not one of "
                         + ", ".join(STANDARDS))
    return {"mhz": mhz, "pol": pol, "symbol_rate": rate, "standard": standard}


def setup_for(name, transponder, lnb_type, volts=None, tone=None):
    """The settings for a satellite, ready for JSON. Given `volts` or `tone` win.

    `tuned` tells whether the receiver is tuned too; if not, `note` says why.
    """
    bands = _BANDS[lnb_type]
    mhz = transponder and transponder["mhz"]
    if volts is None:
        # Without a transponder there is nothing to go by: 18 V is what the dish starts with.
        volts = 13 if transponder and transponder["pol"] in "VR" else 18
    band = next((b for b in bands if mhz and (b[0] <= mhz < b[1] or mhz == bands[-1][1] == b[1])),
                None)
    if tone is None:  # outside the bands and without a transponder: the band most used for TV
        tone = band[3] if band else bands[-1][3]
    note = intermediate = None
    if not transponder:
        note = "no reference transponder is known"
    elif not band:
        note = "the reference transponder is outside the band of the LNB"
    else:
        # The tone, not the transponder, decides which oscillator of the LNB runs.
        oscillator = next((b[2] for b in bands if b[3] == tone), bands[0][2])
        intermediate = math.floor(mhz - oscillator + 0.5)
        if not IF_MIN <= intermediate <= IF_MAX:
            intermediate = None
            note = f"with the tone {_on(tone)} it cannot reach the reference transponder"
    setup = {"transponder": transponder, "if_mhz": intermediate, "volts": volts, "tone": tone,
             "tuned": intermediate is not None, "note": note}
    where = f"{math.floor(mhz + 0.5)} {transponder['pol']}, " if transponder else ""
    receiver = f"receiver at {intermediate} MHz" if setup["tuned"] \
        else f"receiver not tuned: {note}"
    return setup | {"text": f"{name}: {where}{volts} V, tone {_on(tone)}, {receiver}"}


def tune_arguments(setup):
    """(MHz, kbit/s, standard, polarity) for `tune`; the polarity also sets the LNB."""
    return (setup["if_mhz"], setup["transponder"]["symbol_rate"],
            STANDARDS[setup["transponder"]["standard"]],
            (setup["volts"] == 13) + 2 * setup["tone"])


def _on(tone):
    return "on" if tone else "off"
