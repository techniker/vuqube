"""Dish operations on the simulator, and on scripted replies for damaged ones."""
import asyncio
import math

import pytest

from vuqube import driver
from vuqube.driver import Channel, Dish
from vuqube.protocol import ProtocolError, az_to_counts, el_to_counts
from vuqube.simulator import SimTransport
from vuqube.transport import CommandTimeout, LinkDown


def run(scenario, speed=100, **options):
    async def main():
        sim = SimTransport(speed=speed, **options)
        await sim.open()
        try:
            return await asyncio.wait_for(scenario(Dish(sim), sim), 20)
        finally:
            await sim.close()
    return asyncio.run(main())


class Script:
    """A transport that returns the given replies and lets time pass only on demand."""

    def __init__(self, *replies, step=0.05):
        self.replies = list(replies)
        self.step = step
        self.log = []
        self.quiet = []
        self.time = 0.0
        self.connected = True
        self.connection = 1

    def now(self):
        return self.time

    async def command(self, text, timeout=5.0, quiet=0.0):
        self.log.append(text)
        self.quiet.append(quiet)
        self.time += quiet + self.step
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def az(deg):
    return f"\r\nCh1 = {round(az_to_counts(deg) / 4)}\r\n\r\r\nGO>"


def el(deg):
    return f"\r\nCurrent elevation: {el_to_counts(deg):04}\r\r\n\r\r\nGO>"


def dest(deg, count=11741):
    return f"\r\nDest Angle: {deg:4}    Dest Count:      {count}\r\r\n\r\r\nGO>"


EMPTY = "\r\n\r\r\nGO>"


def lnb(volts, tone):
    return (f"\r\nLNB output set to {volts} V\r\r\n Tone output is turned "
            f"{'on' if tone else 'off'}\r\r\n\r\r\nGO>")


def locate(script, expected=lambda value: False, axis="el"):
    return asyncio.run(Dish(script).locate(axis, expected))


def test_an_expected_position_needs_one_sample_after_silence():
    script = Script(el(32))
    assert locate(script, lambda value: value > 30) == pytest.approx(32, abs=0.05)
    assert script.quiet == [driver.EL_SILENCE]


def test_two_samples_that_agree_are_believed_wherever_they_are():
    script = Script(el(20), el(21.5))
    assert locate(script) == pytest.approx(21.5, abs=0.05)
    assert locate(Script(az(130), az(131)), axis="az") == pytest.approx(131, abs=0.1)


def test_a_single_wrong_sample_is_not_believed():
    script = Script(el(36), el(20), el(19))
    assert locate(script) == pytest.approx(19, abs=0.05)


def test_samples_on_two_connections_do_not_confirm_each_other():
    script = Script(el(32), el(32), el(20), el(20))
    dish = Dish(script)

    async def scenario():
        await dish.locate("el", lambda value: False)
        script.connection = 2
        return await dish.locate("el", lambda value: False)
    assert asyncio.run(scenario()) == pytest.approx(20, abs=0.05) and not script.replies


def test_only_a_recent_reading_counts_as_the_first_of_two():
    script = Script(az(100), az(100), az(101), az(110), az(111))
    dish = Dish(script)

    async def scenario():
        await dish.read_az()
        assert await dish.locate("az", lambda value: False) == pytest.approx(101, abs=0.1)
        script.time += 5  # by now it can be anywhere
        return await dish.locate("az", lambda value: False)
    assert asyncio.run(scenario()) == pytest.approx(111, abs=0.1) and not script.replies


def test_readings_beyond_the_stops_are_refused():
    with pytest.raises(ProtocolError, match="impossible"):
        locate(Script(el(60), el(60), el(60), el(60)), lambda value: True)
    dish = Dish(Script(az(-10), az(100), az(100)))
    assert asyncio.run(dish.read_az()) == pytest.approx(100, abs=0.1)


async def arrive(read, target, sim, seconds=10):
    end = sim.now() + seconds
    while abs(await read() - target) > 0.8:
        assert sim.now() < end, "did not arrive"


def test_identity_and_levels():
    async def scenario(dish, sim):
        assert (await dish.version()).cpld == 2
        assert (await dish.nvram())["storedLocation[0].azimuth"] == 11744
        assert abs(await dish.read_az() - 82) < 0.5
        assert abs(await dish.read_el() - 32) < 0.8
        assert 2000 < await dish.read_rf() < 2300
    run(scenario)


def test_moves_arrive():
    async def scenario(dish, sim):
        assert await dish.move_az(90) == (90, 11451)
        await arrive(dish.read_az, 90, sim)
        assert await dish.move_el(40) == (40, 1024)
        await arrive(dish.read_el, 40, sim)
        assert "azangle 90" in sim.log and "elangle 40" in sim.log
    run(scenario, speed=20)


@pytest.mark.parametrize("deg", [4.9, 355.1, -1, 1e9, math.nan, math.inf, "82", None,
                                 True, [82], 1j])
def test_azimuth_outside_the_travel_is_never_sent(deg):
    async def scenario(dish, sim):
        with pytest.raises(ValueError):
            await dish.move_az(deg)
        assert sim.log == []
    run(scenario)


@pytest.mark.parametrize("deg", [16.9, 44.1, 0, -20, math.nan, -math.inf, "32", None, True])
def test_elevation_outside_the_travel_is_never_sent(deg):
    async def scenario(dish, sim):
        with pytest.raises(ValueError):
            await dish.move_el(deg)
        assert sim.log == []
    run(scenario)


def test_targets_are_sent_as_whole_degrees():
    async def scenario(dish, sim):
        for deg in (5, 355, 82.4):
            await dish.move_az(deg)
        for deg in (17, 44, 31.6):
            await dish.move_el(deg)
        assert sim.log == ["azangle 5", "azangle 355", "azangle 82",
                           "elangle 17", "elangle 44", "elangle 32"]
    run(scenario)


def test_a_move_answered_for_another_angle_is_an_error():
    with pytest.raises(ProtocolError):
        asyncio.run(Dish(Script(dest(88))).move_az(82))


@pytest.mark.parametrize("error", [
    CommandTimeout("no echo"), CommandTimeout("no echo", reply=dest(3)), LinkDown("gone")])
def test_a_failed_move_is_not_repeated(error):
    script = Script(error)
    with pytest.raises(type(error)):
        asyncio.run(Dish(script).move_az(82))
    assert script.log == ["azangle 82"]


def test_elevation_is_the_median_of_three_readings_after_silence():
    # One more on the first call, to confirm the first reading.
    script = Script(el(32), el(32), el(32.3), el(32.1), el(32.2), el(32.1), el(31.9))
    dish = Dish(script)
    assert abs(asyncio.run(dish.read_el()) - 32.1) < 0.05
    assert abs(asyncio.run(dish.read_el()) - 32.1) < 0.05
    assert script.log == ["elev"] * 7
    assert set(script.quiet) == {0.2}


def test_elevation_is_read_until_three_successive_readings_agree():
    # Falling back after sustained traffic, as in elev_load.txt at 17 deg.
    counts = (775, 775, 749, 730, 723, 650, 645, 642, 641)
    script = Script(*[f"\r\nCurrent elevation: {count:04}\r\r\n\r\r\nGO>" for count in counts])
    assert abs(asyncio.run(Dish(script).read_el()) - 17) < 0.3
    assert not script.replies[1:]


def test_elevation_that_never_settles_gives_the_latest_median():
    script = Script(*[el(deg) for deg in range(20, 40)])
    value = asyncio.run(Dish(script).read_el())
    assert len(script.log) == 9  # one to confirm the first, then at most eight
    assert abs(value - 27) < 0.1


def settled(*replies, step=0.05):
    """A dish whose azimuth has been read as 82, and its transport."""
    script = Script(az(82), az(82), *replies, step=step)
    dish = Dish(script)
    assert abs(asyncio.run(dish.read_az()) - 82) < 0.1
    script.log.clear()
    return dish, script


def test_a_plausible_azimuth_costs_one_read():
    dish, script = settled(az(82), az(83.2), az(84.4))
    values = [asyncio.run(dish.read_az()) for _ in range(3)]
    assert values == pytest.approx([82, 83.2, 84.4], abs=0.1)
    assert script.log == ["adctest 1"] * 3


def test_a_single_wrong_azimuth_is_not_returned():
    dish, script = settled(az(110), az(82), az(82), az(82))
    assert abs(asyncio.run(dish.read_az()) - 82) < 0.1
    assert script.log == ["adctest 1"] * 3
    assert abs(asyncio.run(dish.read_az()) - 82) < 0.1
    assert script.log == ["adctest 1"] * 4


def test_a_jump_is_accepted_when_it_is_confirmed():
    dish, script = settled(az(110), az(110), az(110))
    assert abs(asyncio.run(dish.read_az()) - 110) < 0.1
    assert abs(asyncio.run(dish.read_az()) - 110) < 0.1
    assert script.log == ["adctest 1"] * 3


def test_readings_that_never_agree_are_an_error():
    dish, script = settled(az(110), az(200), az(20), az(150), az(82))
    with pytest.raises(ProtocolError):
        asyncio.run(dish.read_az())
    assert script.log == ["adctest 1"] * 4
    assert abs(asyncio.run(dish.read_az()) - 82) < 0.1  # the old value still counts


def test_a_long_pause_allows_a_long_way():
    dish, script = settled(az(150))
    script.time += 5
    assert abs(asyncio.run(dish.read_az()) - 150) < 0.1


def test_the_first_reading_after_reconnecting_is_confirmed():
    dish, script = settled(az(82), az(82), az(82))
    script.connection += 1
    asyncio.run(dish.read_az())
    assert script.log == ["adctest 1"] * 2
    asyncio.run(dish.read_az())
    assert script.log == ["adctest 1"] * 3


def test_an_implausible_elevation_is_read_again():
    script = Script(*[el(32)] * 4, el(17), *[el(32)] * 4, *[el(32)] * 3)
    dish = Dish(script)
    asyncio.run(dish.read_el())
    assert abs(asyncio.run(dish.read_el()) - 32) < 0.1
    assert len(script.log) == 9


def test_a_reply_for_another_channel_is_an_error():
    with pytest.raises(ProtocolError):
        asyncio.run(Dish(Script(az(82))).read_rf())


@pytest.mark.parametrize("volts,tone,argument", [
    (0, False, "0"), (13, False, "3"), (14, False, "4"), (18, False, "8"),
    (13, True, "l"), (18, True, "h")])
def test_lnb_supply(volts, tone, argument):
    async def scenario(dish, sim):
        await dish.set_lnb(volts, tone)
        assert sim.log == [f"lnbh23 {argument}", "lnbh23"]
        assert await dish.read_lnb() == (volts, tone)
    run(scenario)


@pytest.mark.parametrize("volts,tone", [(19, False), (0, True), (14, True), (12, False),
                                        ("18", False), (None, False)])
def test_other_lnb_settings_are_refused(volts, tone):
    async def scenario(dish, sim):
        with pytest.raises(ValueError):
            await dish.set_lnb(volts, tone)
        assert sim.log == []
    run(scenario)


def test_an_lnb_setting_that_did_not_take_is_an_error():
    with pytest.raises(ProtocolError):
        asyncio.run(Dish(Script(EMPTY, lnb(14, False))).set_lnb(18, False))


def test_nudges():
    async def scenario(dish, sim):
        for axis, direction in (("az", "cw"), ("az", "ccw"), ("el", "up"), ("el", "down")):
            await dish.nudge(axis, direction)
        assert sim.log == ["aznudge cw", "aznudge ccw", "elnudge up", "elnudge down"]
        for axis, direction in (("az", "up"), ("el", "cw"), ("el", ""), ("x", "up"),
                                ("az", None)):
            with pytest.raises(ValueError):
                await dish.nudge(axis, direction)
        assert len(sim.log) == 4
    run(scenario)


def test_tune():
    async def scenario(dish, sim):
        await dish.tune(1612, 22000, 3, 1)
        assert sim.log == ["tune 1612 22000 3 1"]
        assert await dish.read_lnb() == (13, False)
        for bad in ((1612, 22000, 4, 0), (1612, 22000, 2, 4), (0, 22000, 2, 0),
                    (1612.5, 22000, 2, 0), ("1612", 22000, 2, 0), (1612, -1, 2, 0)):
            with pytest.raises(ValueError):
                await dish.tune(*bad)
        assert len(sim.log) == 2
    run(scenario)


async def channels(dish):
    return [channel async for channel in dish.blind_scan()]


def test_blind_scan_without_channels():
    async def scenario(dish, sim):
        assert await channels(dish) == []
        assert [line.split()[0] for line in sim.log] == ["bs", "bsnc", "bsend"]
    run(scenario, speed=500)


def test_blind_scan_channels_carry_the_raw_reply():
    async def scenario(dish, sim):
        found = await channels(dish)
        assert found and all(isinstance(channel, Channel) for channel in found)
        assert all("GO>" in channel.raw for channel in found)
        assert sim.log[-1] == "bsend"
    run(scenario, speed=500, faults=())


def test_blind_scan_ends_when_the_caller_stops_early():
    async def scenario(dish, sim):
        scan = dish.blind_scan()
        async for _ in scan:
            break
        await scan.aclose()
        assert sim.log[-1] == "bsend"
    run(scenario, speed=500, faults=())


def test_blind_scan_ends_on_cancellation_even_when_cancelled_twice():
    async def scenario(dish, sim):
        task = asyncio.create_task(channels(dish))
        while "bsnc" not in sim.log:
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await sim.command("ver")
        assert [line.split()[0] for line in sim.log] == ["bs", "bsnc", "bsend", "ver"]
    run(scenario, speed=300)


def test_blind_scan_ends_on_an_error():
    script = Script(EMPTY, "\r\n\r\r\nGO>", EMPTY)
    with pytest.raises(ProtocolError):
        asyncio.run(channels(Dish(script)))
    assert script.log[-1] == "bsend"


def test_blind_scan_reports_the_original_error():
    script = Script(EMPTY, CommandTimeout("no prompt"), LinkDown("gone"))
    with pytest.raises(CommandTimeout):
        asyncio.run(channels(Dish(script)))
    assert script.log[-1] == "bsend"


def test_raw_text_reaches_the_console():
    async def scenario(dish, sim):
        assert "Unknown command" in await dish.raw("hello")
        assert sim.log == ["hello"]
    run(scenario)


@pytest.mark.parametrize("text", [
    "azangle", " elangle ", "ELEVMT", "loc", "aznudge", "elnudge", "elangle x", "azangle 8x",
    "azangle -5", "azangle 82 5", "elev x", "azim 1.5", "elevmt up", "loc one", "elev -1"])
def test_raw_moves_need_a_plain_number(text):
    async def scenario(dish, sim):
        with pytest.raises(ValueError):
            await dish.raw(text)
        assert sim.log == []
    run(scenario)


@pytest.mark.parametrize("text", ["elev", "azim", "elev 890", "azim 11741", "loc 1"])
def test_raw_reads_and_numbers_are_sent(text):
    async def scenario(dish, sim):
        await dish.raw(text)
        assert sim.log == [text]
    run(scenario)


def test_a_cut_short_move_on_the_simulator():
    async def scenario(dish, sim):
        sim.set_fault("lost_character", times=1)
        assert (await dish.move_az(170))[0] == 170
        assert sim.log == ["azangle 17", "azangle 170"]
        assert sim.unrequested_move is None
        sim.set_fault("lost_character")
        with pytest.raises(CommandTimeout, match="elangle 4 instead of elangle 40"):
            await dish.move_el(40)
        assert sim.log[2:] == ["elangle 4", "elangle 4"]
        assert sim.unrequested_move[:2] == ("el", 4)
        sim.set_fault("lost_character", False)
        await dish.move_el(40)
    run(scenario)


def test_command_predicates_are_exported():
    assert driver.moves_dish("azangle 82") and driver.blocks_console("bsnc")
