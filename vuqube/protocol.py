"""Parsers for the dish console replies and conversions between counts and degrees.

Parsers take the raw reply text, with its line ends, cursor moves and prompt. A
value only counts once something follows it, so a cut-off reply is rejected.
Reply formats: docs/dish/commands.md. Conversions: docs/dish/limits.md.
"""
import re
from collections import namedtuple

Version = namedtuple("Version", "firmware cpld")
# A started move: axis "az" or "el", target in degrees, and the command it answers.
Move = namedtuple("Move", "axis target command")

_CURSOR_MOVE = re.compile(r"\x1b\[\d*D")
# Related firmware prints this at any time after a move to a count.
_STOPPED = re.compile(r"Stopped at (?:El|Az): *\d+")
_NVRAM_FIELDS = {"satelliteConfig", "elevCalibLowAngle", "elevCalibHighAngle",
                 "locationLat", "locationLong"} | {
    f"storedLocation[{slot}].{part}"
    for slot in range(4) for part in ("azimuth", "elevation", "data")}
_ADC_MAX = 4095  # 12-bit converter
_SUMMARY = r"Average: [\d.]+, SD: [\d.]+, Max: \d+, Min: \d+"


# Commands known not to move the dish, whatever their argument.
_STILL = {"help", "ver", "elevwatch", "azimwatch", "rfwatch", "ir", "nvramread",
          "adctest", "i2cmax", "tune", "lnbh23", "bs", "bsnc", "bsend", "dsqdebug"}
_BSNC_SECONDS = 30.0
_I2C_FAILURE_SECONDS = 2.0


def moves_dish(text):
    """Whether a console command moves the dish, or is not known to leave it still."""
    words = text.lower().split()
    if not words or words[0] in _STILL or words in (["elev"], ["azim"]):
        return False
    return words not in (["scan"], ["scan", "dump"])


def block_seconds(text):
    """How long a console command can keep the console from accepting another one."""
    words = text.lower().split()
    if words[:1] == ["bsnc"]:
        return _BSNC_SECONDS
    if len(words) > 1 and words[0] in ("elevwatch", "azimwatch", "rfwatch"):
        seconds = re.match(r"\d+", words[1])
        return float(seconds[0]) if seconds else 0.0
    if words[:1] == ["ir"] and len(words) > 1:
        return _I2C_FAILURE_SECONDS
    if words[:1] == ["i2cmax"] and {"ndiv", "fdiv"} & set(words):
        return _I2C_FAILURE_SECONDS
    return 0.0


def blocks_console(text):
    return block_seconds(text) > 0


def _move(word, number):
    if word in ("azangle", "elangle"):
        return Move(word[:2], number, f"{word} {number}")
    if word == "azim":
        return Move("az", az_from_counts(number), f"azim {number}")
    return Move("el", el_from_counts(number), f"elev {number}")


def requested_move(text):
    """The Move a console command asks for, or None if it names no angle or count."""
    words = text.lower().split()
    if len(words) == 2 and words[0] in ("azangle", "elangle", "azim", "elev") \
            and re.fullmatch(r"-?[0-9]+", words[1]):
        return _move(words[0], int(words[1]))
    return None


_MOVE_REPLY = re.compile(r"Dest Angle: *(-?\d+) +Dest Count: *(-?\d+)\r"
                         r"|target:( +)(-?\d+) +current: *-?\d+\r")


def moves_heard(text):
    """The moves whose start is reported anywhere in `text`, and where the last one ends.

    `azangle` and `elangle` answer alike, but their counts belong to different scales.
    `azim` and `elev` differ in the padding of the count.
    """
    moves, end = [], 0
    for match in _MOVE_REPLY.finditer(text):
        end = match.end()
        if match[1]:
            angle, count = int(match[1]), int(match[2])
            is_az = abs(count - az_to_counts(angle)) < abs(count - (364.4 + 16.496 * angle))
            moves.append(_move("azangle" if is_az else "elangle", angle))
        else:
            moves.append(_move("elev" if match[3] == " " else "azim", int(match[4])))
    return moves, end


class ProtocolError(Exception):
    """A reply that is not what the command should answer; `raw` holds it."""

    def __init__(self, raw):
        super().__init__(f"unexpected reply: {raw[:200]!r}")
        self.raw = raw


def _search(pattern, raw):
    match = re.search(pattern, _CURSOR_MOVE.sub("", raw))
    if not match:
        raise ProtocolError(raw)
    return match


def parse_version(raw):
    """Reply to `ver`."""
    match = _search(r"Firmware: \$Id: ([^$\r\n]+?) \$\s+CPLD: (\d+)\s", raw)
    return Version(match[1], int(match[2]))


def parse_nvram(raw):
    """Reply to `nvramread`, as field name to value."""
    body = _search(r"Printing current config data from RAM:([\s\S]*?)GO>", raw)[1]
    values = {}
    for line in _STOPPED.sub("", body).splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"(\S+) *= *(-?\d+(\.\d+)?)\s*", line)
        if not match:
            raise ProtocolError(raw)
        values[match[1]] = float(match[2]) if match[3] else int(match[2])
    if not _NVRAM_FIELDS <= values.keys():
        raise ProtocolError(raw)
    return values


def _single_value(pattern, raw):
    """The number in a reply that consists of nothing but `pattern` and the prompt."""
    text = _STOPPED.sub("", raw)
    match = re.fullmatch(rf"[\r\n]*{pattern}[\r\n]+GO>[\r\n]*", text)
    if not match or int(match[1]) > _ADC_MAX:
        raise ProtocolError(raw)
    return int(match[1])


def parse_adc(raw, channel=None):
    """Reply to `adctest <channel>`; `channel` rejects a reply for another one."""
    return _single_value(rf"Ch{'[0-3]' if channel is None else channel} = (\d+)", raw)


def parse_rf(raw):
    """RF level samples from `rfwatch <seconds>`."""
    body = _search(r"Current rfss:([\s\d]*)GO>", _STOPPED.sub("", raw))[1]
    samples = [int(sample) for sample in body.split()]
    # Samples that lost their separator run together into one large number.
    if not samples or max(samples) > _ADC_MAX:
        raise ProtocolError(raw)
    return samples


def _watch_samples(header, degrees, raw):
    """Every sample of a watch reply; anything else in it rejects the whole reply."""
    sample = rf"(\d+) \[[ *]\] \{{({degrees}) deg\}}"
    text = _CURSOR_MOVE.sub("", _STOPPED.sub("", raw))
    body = re.search(rf"{header}((?:\s*{sample})+)\s*{_SUMMARY}\s*GO>", text)
    if not body:
        raise ProtocolError(raw)
    return re.findall(sample, body[1])


def parse_azimuth(raw):
    """(count, whole degrees) samples from `azimwatch <seconds>`."""
    samples = _watch_samples("Current azimuth:", r"\d+", raw)
    return [(int(count), int(deg)) for count, deg in samples]


def parse_elevation(raw):
    """(count, degrees) samples from `elevwatch <seconds>`."""
    samples = _watch_samples("Current elevation:", r"-?\d+\.\d+", raw)
    return [(int(count), float(deg)) for count, deg in samples]


def parse_elev_count(raw):
    """Elevation count from `elev` without an argument."""
    return _single_value(r"Current elevation: *(\d+)", raw)


def parse_lnb(raw):
    """(volts, tone on) from `lnbh23` without an argument."""
    match = _search(r"LNB output set to (\d+) V\s+Tone output is turned (on|off)\s", raw)
    return int(match[1]), match[2] == "on"


def parse_dest(raw):
    """(degrees, destination count) from `azangle` or `elangle`."""
    match = _search(r"Dest Angle: *(-?\d+) +Dest Count: *(-?\d+)\s", raw)
    return int(match[1]), int(match[2])


def az_from_counts(c):
    return (14723 - c) / 36.361


def az_to_counts(deg):
    return round(14723 - 36.361 * deg)


def el_from_counts(c):
    return 0.06067 * c - 22.136


def el_to_counts(deg):
    return round((deg + 22.136) / 0.06067)


def to_compass(dish_az, offset):
    """Compass azimuth of a dish angle; `offset` is the configured heading offset."""
    return (offset + dish_az) % 360


def to_dish(compass_az, offset):
    """Dish angle that looks to a compass azimuth."""
    return (compass_az - offset) % 360
