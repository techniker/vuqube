"""Parser and conversion tests, run against replies captured from the dish."""
import ast
import re
from pathlib import Path

import pytest

from vuqube import protocol
from vuqube.protocol import ProtocolError

CAPTURES = Path(__file__).parent.parent / "docs" / "dish" / "captures"


def quoted(name, command):
    """Raw replies to `command` in a capture that stores them as Python reprs."""
    text = (CAPTURES / name).read_text()
    pattern = rf"'{re.escape(command)}' \[[\d.]+s\][ \n]('(?:[^'\\\n]|\\.)*')"
    replies = [ast.literal_eval(match) for match in re.findall(pattern, text)]
    assert replies, f"no {command!r} in {name}"
    return replies


def printed(name, command):
    """The raw reply to `command` from a capture printed for reading.

    There `<CR>` + newline stands for CR CR LF and a newline for CR LF. The byte
    count in the section header proves that the reply was restored exactly.
    """
    text = (CAPTURES / name).read_bytes().decode("latin-1")
    match = re.search(rf"^=== '{re.escape(command)}' \((\d+) bytes\)\n", text, re.M)
    assert match, f"no {command!r} in {name}"
    size = int(match[1])
    raw = ""
    for line in text[match.end():].split("\n"):
        raw += line[:-4] + "\r\r\n" if line.endswith("<CR>") else line + "\r\n"
        if len(raw) >= size:
            break
    assert len(raw) == size
    return raw


VERSION = printed("ro1.txt", "ver")
NVRAM = quoted("nvram_before.txt", "nvramread")[0]
RFWATCH = printed("adc.txt", "rfwatch 1")
AZIMWATCH = quoted("nvram_before.txt", "azimwatch 1")[0]
ELEVWATCH = quoted("nvram_before.txt", "elevwatch 1")[0]
ELEVWATCH_MOVING = printed("move1.txt", "elevwatch 1")
ELEV = quoted("position_noargs.txt", "elev")[0]
AZIM = quoted("position_noargs.txt", "azim")[0]
LNB = quoted("lnbh23.txt", "lnbh23")
DEST_170 = ast.literal_eval(
    next(line for line in (CAPTURES / "dyn.txt").read_text().splitlines()
         if "Dest Angle:  170" in line))
DURATION = quoted("reads.txt", "rfwatch")[0]


def test_version():
    version = protocol.parse_version(VERSION)
    assert version.firmware == "perosa.h 648 2013-03-24 15:22:28Z rudrava"
    assert version.cpld == 2


def test_nvram():
    values = protocol.parse_nvram(NVRAM)
    assert len(values) == 17
    assert values["satelliteConfig"] == 1
    assert isinstance(values["satelliteConfig"], int)
    assert values["elevCalibLowAngle"] == 26.399999
    assert values["elevCalibHighAngle"] == 44.599998
    assert values["storedLocation[0].azimuth"] == 11744
    assert values["storedLocation[3].data"] == 1
    assert values["locationLong"] == 1000


def test_truncated_nvram_is_rejected():
    with pytest.raises(ProtocolError):
        protocol.parse_nvram(NVRAM[:NVRAM.index("locationLat")])


def test_adc():
    assert protocol.parse_adc("\r\nCh2 = 2152\r\n\r\nGO>") == 2152
    assert protocol.parse_adc(printed("adc.txt", "adctest 3")) == 0


def test_cut_off_number_is_rejected():
    with pytest.raises(ProtocolError):
        protocol.parse_adc("\r\nCh2 = 21")


def test_rf_samples():
    samples = protocol.parse_rf(RFWATCH)
    assert len(samples) == 20
    assert samples[0] == 2151
    assert all(2100 < sample < 2200 for sample in samples)


def test_azimuth_samples():
    samples = protocol.parse_azimuth(AZIMWATCH)
    assert len(samples) == 20
    assert samples[0] == (11735, 83)


def test_elevation_samples():
    samples = protocol.parse_elevation(ELEVWATCH)
    assert len(samples) == 20
    assert samples[0] == (913, 33.26)


def test_elevation_samples_flagged_while_moving():
    assert "[*]" in ELEVWATCH_MOVING
    assert len(protocol.parse_elevation(ELEVWATCH_MOVING)) == 20


def test_elevation_count():
    assert protocol.parse_elev_count(ELEV) == 902


def test_stopped_notice_is_tolerated():
    # Printed by related firmware at any time after a move to a count.
    notice = "Stopped at El: 915\r\n"
    assert protocol.parse_elev_count(notice + ELEV) == 902
    rf = RFWATCH.replace("\x1b[5D", notice + "\x1b[5D", 1)
    assert len(protocol.parse_rf(rf)) == 20


def test_lnb():
    reports = [protocol.parse_lnb(raw) for raw in LNB]
    assert reports[0] == (18, False)
    assert {(0, False), (13, True), (18, True), (14, False)} <= set(reports)


def test_destination():
    assert protocol.parse_dest(DEST_170) == (170, 8542)
    assert protocol.parse_dest(quoted("nvram_after.txt", "elangle 32")[0]) == (32, 892)


@pytest.mark.parametrize("parse", [
    protocol.parse_version, protocol.parse_nvram, protocol.parse_adc,
    protocol.parse_rf, protocol.parse_azimuth, protocol.parse_elevation,
    protocol.parse_elev_count, protocol.parse_lnb, protocol.parse_dest,
])
@pytest.mark.parametrize("raw", [
    "", "Unknown command, sorry...", "\r\n\r\r\nGO>\r\r\n", DURATION,
])
def test_unexpected_reply_raises_with_the_raw_text(parse, raw):
    with pytest.raises(ProtocolError) as error:
        parse(raw)
    assert error.value.raw == raw


def test_replies_are_not_mistaken_for_each_other():
    with pytest.raises(ProtocolError):
        protocol.parse_elev_count(ELEVWATCH)
    with pytest.raises(ProtocolError):
        protocol.parse_elevation(ELEV)
    with pytest.raises(ProtocolError):
        protocol.parse_azimuth(AZIM)


def test_azimuth_conversion():
    assert abs(protocol.az_from_counts(9196) - 152) < 0.1
    assert abs(protocol.az_from_counts(11560) - 87) < 0.1


def test_elevation_conversion():
    assert abs(protocol.el_from_counts(965) - 36.41) < 0.05


def test_degrees_to_counts():
    # The firmware's own destination counts, within the fit error.
    assert abs(protocol.az_to_counts(170) - 8542) <= 1
    assert abs(protocol.el_to_counts(32) - 892) <= 1
    for count in (638, 899, 1054):
        assert protocol.el_to_counts(protocol.el_from_counts(count)) == count
    assert isinstance(protocol.az_to_counts(82.5), int)


def test_compass():
    # Clockwise, as seen on the dish: from 90 to 180 its compass goes up.
    assert protocol.to_compass(90, 0) == 90
    assert protocol.to_compass(0, 0) == 0
    assert protocol.to_compass(10, 100) == 110
    assert protocol.to_compass(300, 100) == 40
    assert protocol.to_dish(40, 100) == 300


WATCHES = [(protocol.parse_azimuth, AZIMWATCH), (protocol.parse_elevation, ELEVWATCH)]
SAMPLED = WATCHES + [(protocol.parse_rf, RFWATCH)]


@pytest.mark.parametrize("parse,raw", SAMPLED)
def test_every_cut_off_sample_reply_is_rejected(parse, raw):
    for length in range(raw.index("GO>") + 3):
        with pytest.raises(ProtocolError):
            parse(raw[:length])


@pytest.mark.parametrize("parse,raw", WATCHES)
@pytest.mark.parametrize("junk", ["?", "\x00"])
def test_a_damaged_byte_anywhere_in_a_watch_reply_is_rejected(parse, raw, junk):
    for index in range(raw.index("Current"), raw.index("GO>") + 3):
        with pytest.raises(ProtocolError):
            parse(raw[:index] + junk + raw[index + 1:])


@pytest.mark.parametrize("parse,raw,good,bad", [
    (protocol.parse_azimuth, AZIMWATCH, "11735", "11\x0035"),
    (protocol.parse_elevation, ELEVWATCH, "913", "9?3"),
])
def test_the_tail_of_a_damaged_number_is_not_a_sample(parse, raw, good, bad):
    assert good in raw
    with pytest.raises(ProtocolError):
        parse(raw.replace(good, bad, 1))


@pytest.mark.parametrize("parse,raw", WATCHES)
def test_stopped_notice_between_watch_samples_is_tolerated(parse, raw):
    second = raw.index("\x1b", raw.index("\x1b") + 1)
    noisy = raw[:second] + "Stopped at El: 915\r\n" + raw[second:]
    assert parse(noisy) == parse(raw)


def test_rf_samples_run_together_are_rejected():
    joined = RFWATCH.replace("2151 \x1b[5D", "2151", 1)
    assert joined != RFWATCH
    with pytest.raises(ProtocolError):
        protocol.parse_rf(joined)


@pytest.mark.parametrize("value,valid", [(0, True), (4095, True), (4096, False),
                                         (21512152, False)])
def test_adc_values_must_fit_twelve_bits(value, valid):
    replies = [(protocol.parse_adc, f"\r\nCh2 = {value}\r\n\r\r\nGO>"),
               (protocol.parse_rf, f"\r\nCurrent rfss: {value} \r\r\nGO>")]
    for parse, raw in replies:
        if valid:
            parse(raw)
        else:
            with pytest.raises(ProtocolError):
                parse(raw)


@pytest.mark.parametrize("key", sorted(protocol.parse_nvram(NVRAM)))
def test_nvram_without_any_one_field_is_rejected(key):
    damaged = re.sub(rf"{re.escape(key)} +=[^\n]*\n", "", NVRAM)
    assert damaged != NVRAM
    with pytest.raises(ProtocolError):
        protocol.parse_nvram(damaged)


ADC = "\r\nCh2 = 2152\r\n\r\r\nGO>\r\r\n"


@pytest.mark.parametrize("parse,raw", [
    (protocol.parse_adc, "Ch2 = 21 52\r\n\r\nGO>"),
    (protocol.parse_adc, ADC.replace("GO>", "")),
    (protocol.parse_adc, "x" + ADC),
    (protocol.parse_adc, ADC + "x"),
    (protocol.parse_adc, ADC + ADC),
    (protocol.parse_adc, ADC.replace("2152", "-152")),
    (protocol.parse_elev_count, ELEV.replace("0902", "09 02")),
    (protocol.parse_elev_count, ELEV.replace("0902", "9999")),
    (protocol.parse_elev_count, ELEV.replace("GO>", "")),
    (protocol.parse_elev_count, ELEV.replace("0902", "0902 7")),
    (protocol.parse_elev_count, ELEV + ELEV),
])
def test_a_single_value_reply_must_match_as_a_whole(parse, raw):
    with pytest.raises(ProtocolError):
        parse(raw)


@pytest.mark.parametrize("parse,raw", [
    (protocol.parse_adc, ADC), (protocol.parse_elev_count, ELEV)])
def test_a_damaged_byte_in_a_single_value_reply_is_rejected(parse, raw):
    text = raw.strip("\r\n")
    for index in range(len(text)):
        with pytest.raises(ProtocolError):
            parse(text[:index] + "?" + text[index + 1:])


def test_adc_reply_for_another_channel_is_rejected():
    assert protocol.parse_adc(ADC, channel=2) == 2152
    with pytest.raises(ProtocolError):
        protocol.parse_adc(ADC, channel=1)


def test_captured_elevation_counts_are_accepted():
    for raw in quoted("nvram_after.txt", "elev") + quoted("position_noargs.txt", "elev"):
        assert 596 <= protocol.parse_elev_count(raw) <= 1123  # extremes ever captured


@pytest.mark.parametrize("text,moves", [
    ("azangle 82", True), ("AZANGLE 82", True), ("elangle", True), ("elev 900", True),
    ("azim 11800", True), ("elnudge up", True), ("aznudge cw", True), ("loc 1", True),
    ("elevmt", True), ("scan start", True), ("cal", True), ("reset", True),
    ("nonsense", True),
    ("elev", False), ("azim", False), ("scan", False), ("scan dump", False),
    ("adctest 1", False), ("tune 1612 22000 2 0", False), ("bsnc", False),
    ("lnbh23 8", False), ("help", False), ("", False),
])
def test_moves_dish(text, moves):
    assert protocol.moves_dish(text) is moves


@pytest.mark.parametrize("text,seconds", [
    ("bsnc", 30), ("elevwatch 3", 3), ("azimwatch 1", 1), ("rfwatch 10", 10),
    ("rfwatch", 0), ("ir 96 0", 2), ("ir", 0), ("i2cmax r ndiv", 2),
    ("i2cmax r cplin", 0), ("adctest 1", 0), ("", 0),
])
def test_block_seconds(text, seconds):
    assert protocol.block_seconds(text) == seconds
    assert protocol.blocks_console(text) is (seconds > 0)


@pytest.mark.parametrize("raw,moves", [
    (DEST_170, [("az", 170, "azangle 170")]),
    (quoted("nvram_after.txt", "elangle 32")[0], [("el", 32, "elangle 32")]),
    ("\r\nDest Angle:    3    Dest Count:        414\r\r\n", [("el", 3, "elangle 3")]),
    ("\r\nDest Angle:    3    Dest Count:      14614\r\r\n", [("az", 3, "azangle 3")]),
    (quoted("count_moves.txt", "elev 920")[0], [("el", 33.68, "elev 920")]),
    (quoted("count_moves.txt", "azim 11800")[0], [("az", 80.39, "azim 11800")]),
    ("\r\nDest Angle:    3    Dest Count:        41", []),  # not complete yet
    (ELEV, []),
])
def test_moves_heard(raw, moves):
    heard, end = protocol.moves_heard(raw)
    assert [(axis, round(target, 2), command) for axis, target, command in heard] == moves
    assert protocol.moves_heard(raw[end:])[0] == []


def test_axes_are_told_apart_at_every_angle():
    for deg in range(0, 361):
        for command, count in (("azangle", protocol.az_to_counts(deg)),
                               ("elangle", round(364.4 + 16.496 * deg))):
            raw = f"Dest Angle:{deg:5}    Dest Count:{count:11}\r\r\n"
            assert protocol.moves_heard(raw)[0][0].command == f"{command} {deg}"


def test_requested_move():
    assert protocol.requested_move("AZANGLE  082").command == "azangle 82"
    assert protocol.requested_move("elev 920").axis == "el"
    for text in ("elev", "azangle", "azangle x", "ver", "", "aznudge cw"):
        assert protocol.requested_move(text) is None
