"""The simulated console: captured reply formats, measured motion, faults."""
import asyncio
import gc
import re

import pytest

from test_protocol import AZIMWATCH, ELEVWATCH, NVRAM, RFWATCH, VERSION, printed, quoted
from vuqube import protocol, simulator
from vuqube.simulator import SimTransport
from vuqube.transport import CommandTimeout, LinkDown


def run(scenario, speed=200, **options):
    async def main():
        sim = SimTransport(speed=speed, **options)
        await sim.open()
        try:
            return await asyncio.wait_for(scenario(sim), 20)
        finally:
            await sim.close()
    return asyncio.run(main())


def reply_to(text, **options):
    return run(lambda sim: sim.command(text), **options)


def shape(raw):
    """A reply up to its prompt, with the numbers and the moving mark masked."""
    text = raw[:raw.index("GO>") + 3].replace("[*]", "[ ]")
    text = re.sub(r"Average.*?Min: \d+", "SUMMARY", text)
    return re.sub(r"\d", "0", text)


@pytest.mark.parametrize("command,captured", [
    ("help", printed("help.txt", "help")),
    ("ver", VERSION),
    ("nvramread", NVRAM),
    ("adctest 1", printed("adc.txt", "adctest 1")),
    ("adctest 3", printed("adc.txt", "adctest 3")),
    ("rfwatch 1", RFWATCH),
    ("azimwatch 1", AZIMWATCH),
    ("elevwatch 1", ELEVWATCH),
    ("elev", quoted("position_noargs.txt", "elev")[0]),
    ("azim", quoted("position_noargs.txt", "azim")[0]),
    ("elev 920", quoted("count_moves.txt", "elev 920")[0]),
    ("azim 11800", quoted("count_moves.txt", "azim 11800")[0]),
    ("azangle 82", quoted("nvram_after.txt", "azangle 82")[0]),
    ("elangle 32", quoted("nvram_after.txt", "elangle 32")[0]),
    ("aznudge cw", printed("move1.txt", "aznudge cw")),
    ("lnbh23", quoted("lnbh23.txt", "lnbh23")[0]),
    ("lnbh23 8", quoted("lnbh23.txt", "lnbh23 8")[0]),
    ("lnbh23 13", quoted("lnbh23.txt", "lnbh23 13")[0]),
    ("dsqdebug", quoted("lnbh23.txt", "dsqdebug")[0]),
    ("tune 1612 22000 2 0", quoted("receiver.txt", "tune 1612 22000 2 0")[0]),
    ("bs 1200 1240 40000 20000 30000",
     quoted("receiver.txt", "bs 1200 1240 40000 20000 30000")[0]),
    ("bsend", quoted("receiver.txt", "bsend")[0]),
    ("i2cmax r ndiv", printed("move1.txt", "i2cmax r ndiv")),
    ("i2cmax r cplin", printed("move1.txt", "i2cmax r cplin")),
    ("scan", quoted("scan_usage.txt", "scan")[0]),
    ("scan dump", quoted("scan_usage.txt", "scan dump")[0]),
    ("elevwatch", quoted("reads.txt", "elevwatch")[0]),
    ("nonsense", "\r\nUnknown command, sorry...\r\r\n\r\r\nGO>\r\r\n"),
    ("", "\r\r\nGO>\r\r\n"),
])
def test_replies_have_the_captured_format(command, captured):
    assert shape(reply_to(command)) == shape(captured)


def test_blind_scan_without_a_tuner_finds_nothing_after_30_s():
    async def scenario(sim):
        start = sim.now()
        raw = await sim.command("bsnc")
        assert raw == "\r\n\r\nNo more channels\r\n\r\r\nGO>"
        assert sim.now() - start >= 30
    run(scenario, speed=300)


@pytest.mark.parametrize("command", ["nvramwrite", "iw 1 2 3", "cal", "reset"])
def test_commands_never_sent_to_the_dish_are_logged_and_harmless(command):
    async def scenario(sim):
        before = await sim.command("nvramread"), sim.position
        await sim.command(command)
        assert sim.log == ["nvramread", command]
        assert (await sim.command("nvramread"), sim.position) == before
    run(scenario)


async def track(sim, seconds):
    end = sim.now() + seconds
    path = []
    while sim.now() < end:
        path.append(sim.position)
        await asyncio.sleep(0)
    path.append(sim.position)  # the last pass can have been long ago on a busy machine
    return path


def test_moves_return_at_once_and_take_the_measured_time():
    async def scenario(sim):
        start = sim.now()
        await sim.command("azangle 170")
        assert sim.now() - start < 1
        assert sim.position[0] < 100
        while abs(sim.position[0] - 170) > 0.8:
            await asyncio.sleep(0)
        assert 3.5 < sim.now() - start < 6.5  # measured: 4.3 s
    run(scenario, speed=50)


def test_a_move_from_rest_starts_after_the_measured_delay():
    axis = simulator.SimTransport()._az
    axis.target = 90
    axis.advance(0.1)
    assert axis.position == 82 and axis.moving
    axis.advance(0.2)
    assert axis.position > 82.5
    axis.target = 95  # no new delay while in motion
    before = axis.position
    axis.advance(0.05)
    assert axis.position > before


def test_a_new_target_replaces_the_running_one_after_an_overshoot():
    async def scenario(sim):
        await sim.command("azangle 170")
        while sim.position[0] < 110:
            await asyncio.sleep(0)
        await sim.command("azangle 110")
        path = [az for az, _ in await track(sim, 8)]
        assert 112.5 < max(path) < 118
        assert abs(path[-1] - 110) < 0.8
    run(scenario, speed=20)


@pytest.mark.parametrize("command,stop", [("elangle 60", 45.0), ("elangle 0", 14.7)])
def test_elevation_ends_at_the_hard_stops(command, stop):
    async def scenario(sim):
        await sim.command(command)
        path = [el for _, el in await track(sim, 12)]
        assert path[-1] == stop
        assert 14.7 <= min(path) and max(path) <= 45.0
        await sim.command("elangle 32")
        assert abs((await track(sim, 8))[-1][1] - 32) < 0.8
    run(scenario)


def test_the_same_commands_give_the_same_replies():
    async def scenario(sim):
        return [await sim.command("adctest 2") for _ in range(20)]
    assert run(scenario) == run(scenario)


def test_the_scene_has_a_clear_peak_and_an_arc_within_reach():
    async def level(sim, az, el):
        await sim.command(f"azangle {round(az)}")
        await sim.command(f"elangle {round(el)}")
        await track(sim, 25)
        return protocol.parse_adc(await sim.command("adctest 2"))

    async def scenario(sim):
        peak = simulator.PEAK
        floor = await level(sim, peak.az + 15, peak.el)
        assert await level(sim, peak.az, peak.el) > floor + 400
        best = simulator.ARC[2]
        assert await level(sim, best.az, best.el) > floor + 100
        await sim.command("lnbh23 0")
        assert protocol.parse_adc(await sim.command("adctest 2")) < 1300
    run(scenario, speed=500)
    assert len(simulator.ARC) >= 5
    for spot in (simulator.PEAK, *simulator.ARC):
        assert 5 < spot.az < 355 and 17 < spot.el < 44


@pytest.mark.parametrize("steering_error,low", [(True, (1.0, 3.0)), (False, (-0.4, 0.4))])
def test_constant_polling_makes_elevation_stop_low_until_it_ends(steering_error, low):
    async def scenario(sim):
        await sim.command("elangle 25")
        end = sim.now() + 4
        while sim.now() < end:
            await sim.command("adctest 1")
        assert low[0] < 25 - sim.position[1] < low[1]  # elev_load.txt: 1.5-2.9 deg
        await sim.sleep(3)
        assert sim.position[1] == pytest.approx(25, abs=0.4)
        while sim.now() < end + 6:
            await sim.command("adctest 1")
        assert sim.position[1] == pytest.approx(25, abs=0.4)  # at rest it stays
    run(scenario, speed=2, steering_error=steering_error)


def test_a_stray_move_starts_without_a_word():
    async def scenario(sim):
        before = sim.position
        sim.set_fault("stray")
        await sim.sleep(2)
        assert sim.log == [] and sim.unrequested_move is None
        assert abs(sim.position[0] - before[0]) > 2 and abs(sim.position[1] - before[1]) > 1
    run(scenario, speed=20)


def test_serial_traffic_raises_the_elevation_reading():
    async def scenario(sim):
        silent = protocol.parse_elev_count(await sim.command("elev", quiet=1))
        for _ in range(40):
            await sim.command("adctest 1")
        busy = protocol.parse_elev_count(await sim.command("elev"))
        quiet = protocol.parse_elev_count(await sim.command("elev", quiet=1))
        assert busy > silent + 10
        assert abs(quiet - silent) <= 6
    run(scenario, speed=1)


def test_stall_stops_the_motors_and_can_be_cleared():
    async def scenario(sim):
        sim.set_fault("stall")
        await sim.command("azangle 90")
        assert (await track(sim, 5))[-1][0] == 82
        sim.set_fault("stall", False)
        assert abs((await track(sim, 5))[-1][0] - 90) < 0.8
    run(scenario)


def test_unplugging_fails_running_and_queued_commands_without_replay():
    async def scenario(sim):
        commands = [asyncio.create_task(sim.command(text))
                    for text in ("bsnc", "azangle 90")]
        await asyncio.sleep(0.01)
        sim.set_fault("unplug")
        assert not sim.connected
        results = await asyncio.gather(*commands, return_exceptions=True)
        assert [type(result) for result in results] == [LinkDown] * 2
        with pytest.raises(LinkDown):
            await sim.command("ver")
        before = sim.connection
        sim.set_fault("unplug", False)
        assert sim.connected and sim.connection == before + 1
        await sim.command("ver")
        assert sim.log == ["bsnc", "ver"]
    run(scenario, speed=1)


def test_a_cancelled_command_finishes_before_the_next_one():
    async def scenario(sim):
        first = asyncio.create_task(sim.command("rfwatch 2"))
        queued = asyncio.create_task(sim.command("azangle 90"))
        await asyncio.sleep(0.01)
        start = sim.now()
        first.cancel()
        queued.cancel()
        await sim.command("ver")
        assert sim.now() - start > 1
        assert sim.log == ["rfwatch 2", "ver"]
    run(scenario, speed=20)


def test_the_timeout_is_honoured_and_a_busy_console_takes_nothing():
    async def scenario(sim):
        start = sim.now()
        with pytest.raises(CommandTimeout):
            await sim.command("adctest 1", timeout=0.001)
        await sim.command("bsnc", timeout=1)  # 30 s are known
        assert sim.now() - start >= 30
    run(scenario)


def test_a_console_that_does_not_reply():
    async def scenario(sim):
        sim.set_fault("no_reply")
        start = sim.now()
        with pytest.raises(CommandTimeout):
            await sim.command("azangle 90", timeout=2)
        assert sim.now() - start >= 2
        with pytest.raises(CommandTimeout):
            await sim.command("ver", timeout=2)
        assert sim.log == ["azangle 90"]  # nothing is sent until the console is back
        assert abs((await track(sim, 5))[-1][0] - 90) < 0.8
        sim.set_fault("no_reply", False)
        assert "CPLD" in await sim.command("ver")
    run(scenario)


def test_a_lost_character_cuts_other_commands_short():
    async def scenario(sim):
        sim.set_fault("lost_character", times=1)
        with pytest.raises(CommandTimeout) as error:
            await sim.command("ver")
        assert "Unknown command" in error.value.reply
        assert sim.log == ["ve"] and sim.unrequested_move is None
        assert "CPLD" in await sim.command("ver")
    run(scenario)


def test_a_cut_short_move_without_a_number_is_a_timeout():
    async def scenario(sim):
        sim.set_fault("lost_character", times=1)
        with pytest.raises(CommandTimeout):
            await sim.command("azangle xy")
        assert sim.log == ["azangle x"]
    run(scenario)


def test_a_lost_only_digit_is_typed_again():
    async def scenario(sim):
        sim.set_fault("lost_character", times=1)
        with pytest.raises(CommandTimeout):
            await sim.command("azangle 7")
        assert sim.log == ["azangle 7"] and sim.unrequested_move is None
    run(scenario)


def test_unknown_faults_and_unsafe_text_are_rejected():
    with pytest.raises(ValueError):
        SimTransport(faults=("gremlins",))

    async def scenario(sim):
        with pytest.raises(ValueError):
            await sim.command("ver\r")
        assert sim.log == []
    run(scenario)


def test_a_link_loss_after_the_caller_has_gone_is_silent():
    async def scenario(sim):
        problems = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: problems.append(context["message"]))
        call = asyncio.ensure_future(sim.command("bsnc"))
        await asyncio.sleep(0.01)
        call.cancel()
        await asyncio.sleep(0)
        sim.set_fault("unplug")
        await asyncio.sleep(0.05)
        del call
        gc.collect()
        assert problems == []
    run(scenario)
