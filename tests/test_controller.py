"""The controller on the simulated dish: limits, exclusion, STOP, faults, telemetry."""
import asyncio
import contextlib
import itertools
import json
import math
import os
import random
import re
import stat
import time
from unittest import mock

import pytest
from pytest import raises

from vuqube import stopping
from vuqube.config import Config
from vuqube.controller import Controller
from vuqube.driver import Dish, blocks_console, moves_dish
from vuqube.errors import (BackupFailed, Busy, Faulted, LeaseEnded, Locked, NoPowerSwitch,
                           OutOfLimits, PowerSwitchFailed, Stopped, Unreachable)
from vuqube.protocol import Move, ProtocolError, el_to_counts
from vuqube.simulator import SimTransport
from vuqube.transport import CommandTimeout, LinkDown


def run(scenario, tmp_path, speed=20, changes=None, power_switch=None, faults=("tuner_dead",),
        transport=SimTransport, patience=4):
    """Run `scenario(controller, sim)`; no task and no unhandled error may be left.

    The clock runs faster than real time, so on a busy machine a hold can be late for no
    reason of its own. It has `patience` times as long as usual; tests about late holds
    use 1.
    """
    async def main():
        problems = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: problems.append(context))
        sim = transport(speed=speed, faults=faults)
        controller = Controller(Dish(sim), Config().update(changes or {}), tmp_path,
                                power_switch)
        await controller.start()
        try:
            return await asyncio.wait_for(scenario(controller, sim), 20)
        finally:
            await controller.close()
            assert asyncio.all_tasks() == {asyncio.current_task()}
            assert not problems
    limits = {axis: patience * limit for axis, limit in stopping._PROMPT.items()}
    with mock.patch.object(stopping, "_PROMPT", limits):
        return asyncio.run(main())


class Recording(SimTransport):
    """Keeps where the dish really was when it took each move."""

    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.accepted = []

    def _reply(self, text, start):
        if moves_dish(text):
            self.accepted.append((text, self.position))
        return super()._reply(text, start)

    def held_at(self, axis):
        """The degrees of the last move of an axis, and its true position at that time."""
        text, position = [entry for entry in self.accepted if entry[0].startswith(axis)][-1]
        return int(text.split()[1]), position[axis == "el"]


async def until(condition, seconds=10):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.002)


def set_speed(sim, speed):
    now = sim.now()
    sim._speed, sim._started = speed, time.monotonic() - now / speed


async def positions_known(c):
    """The dish has been read and seen at rest."""
    sim, speed = c._transport, c._transport._speed
    set_speed(sim, 200)
    await until(lambda: c.snapshot()["az"]["available"] and c.snapshot()["el"]["available"]
                and state(c) == "idle")
    set_speed(sim, speed)


def state(c):
    return c.snapshot()["state"]


def moves(sim):
    return [line for line in sim.log if moves_dish(line)]


def place(sim, az, el):
    for axis, value in ((sim._az, az), (sim._el, el)):
        axis.position = axis._target = value
        axis.velocity = 0.0


def changes_something(line):
    return moves_dish(line) or re.match(r"(lnbh23|dsqdebug|tune|bs|i2cmax w) ?\S", line)


# Start and telemetry

def test_starting_only_reads(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await until(lambda: c.snapshot()["lnb_volts"]["available"]
                    and c.snapshot()["firmware"]["available"])
        assert sim.log and not [line for line in sim.log if changes_something(line)]
        s = c.snapshot()
        assert s["state"] == "idle" and s["link"] == "up" and s["fault"] is None
        assert s["az"]["value"] == pytest.approx(82, abs=0.3) and s["az"]["unit"] == "deg"
        assert s["el"]["value"] == pytest.approx(32, abs=0.5)
        assert s["lnb_volts"]["value"] == 18 and s["lnb_tone"]["value"] is False
        assert s["cpld"]["value"] == 2 and "perosa" in s["firmware"]["value"]
        assert not s["tuner"]["available"] and not s["hard_stop"]
        for name in ("az", "el", "rf", "compass_az", "lnb_volts", "tuner", "firmware"):
            assert set(s[name]) == {"value", "unit", "ts", "available"}
        json.dumps(s, allow_nan=False)
    run(scenario, tmp_path)


def test_a_dish_that_is_unplugged_at_the_start_is_offline(tmp_path):
    async def scenario(c, sim):
        assert state(c) == "offline" and not c.snapshot()["az"]["available"]
        with raises(LinkDown):
            await c.goto(az=100)
        sim.set_fault("unplug", False)
        await positions_known(c)
        assert state(c) == "idle"
    run(scenario, tmp_path, faults=("unplug",))


def test_compass_azimuth_follows_the_configured_offset(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        c.configure(Config().update({"orientation.heading_offset": 300}))
        compass = c.snapshot()["compass_az"]
        assert compass["value"] is None and not compass["available"]  # not aligned
        c.configure(Config().update({"orientation.heading_offset": 300,
                                     "orientation.aligned": True}))
        s = c.snapshot()
        assert s["compass_az"]["value"] == pytest.approx((300 + s["az"]["value"]) % 360)
        assert s["compass_az"]["ts"] == s["az"]["ts"]
    run(scenario, tmp_path)


def test_azimuth_is_read_faster_while_it_moves(tmp_path):
    async def reads(sim, seconds):
        before, start = sim.log.count("adctest 1"), sim.now()
        await until(lambda: sim.now() > start + seconds)
        return (sim.log.count("adctest 1") - before) / (sim.now() - start)

    async def scenario(c, sim):
        await positions_known(c)
        idle = await reads(sim, 6)
        await c.goto(az=300)
        moving = await reads(sim, 6)
        assert idle < 1.5 and 2.5 < moving < 5.6
    run(scenario, tmp_path, speed=10)


def test_little_is_sent_while_elevation_moves(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        before = c.snapshot()["el"]
        await c.goto(el=20)
        start = sim.now()
        sim.log.clear()
        await until(lambda: sim.now() > start + 1.5)
        s = c.snapshot()
        assert s["moving"] == {"az": False, "el": True} and s["el"] == before
        assert sim.log.count("adctest 1") <= 4 and sim.log.count("elev") <= 1
    run(scenario, tmp_path, speed=10)


def test_a_value_that_cannot_be_read_is_unavailable_and_keeps_its_time(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        sim.set_fault("no_reply")
        await until(lambda: not c.snapshot()["az"]["available"])
        value = c.snapshot()["az"]
        assert value["value"] == pytest.approx(82, abs=0.3) and value["ts"]
        assert c.snapshot()["link"] == "silent"
        sim.set_fault("no_reply", False)
        await until(lambda: c.snapshot()["az"]["available"])
        assert c.snapshot()["az"]["ts"] > value["ts"] and c.snapshot()["link"] == "up"
    run(scenario, tmp_path, speed=50)


@pytest.mark.parametrize("faults,answers", [(("tuner_dead",), False), ((), True)])
def test_the_tuner_is_available_only_once_it_has_answered(tmp_path, faults, answers):
    async def scenario(c, sim):
        await positions_known(c)
        assert not c.snapshot()["tuner"]["available"]
        await c.raw("i2cmax r ndiv")
        assert c.snapshot()["tuner"]["available"] is answers
        assert c.snapshot()["tuner"]["ts"]
    run(scenario, tmp_path, faults=faults, speed=50)


# Limits and moves

@pytest.mark.parametrize("target", [
    {"az": 358}, {"az": 4.9}, {"el": 80}, {"el": 16}, {"az": math.nan}, {"az": "100"},
    {"az": True}, {"az": math.inf}, {"az": 100, "el": 80}])
def test_targets_outside_the_limits_send_nothing(tmp_path, target):
    async def scenario(c, sim):
        with raises(OutOfLimits):
            await c.goto(**target)
        assert moves(sim) == []
    run(scenario, tmp_path)


def test_limits_are_inclusive_and_changed_ones_apply_at_once(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        assert await c.goto(az=355, el=44) == {"az": 355, "el": 44}
        await c.wait_idle()
        c.configure(Config().update({"limits.az_max": 100.6, "limits.az_min": 60}))
        with raises(OutOfLimits):
            await c.goto(az=101)
        assert await c.goto(az=100.6) == {"az": 100}  # 101 would lie outside
    run(scenario, tmp_path)


def test_goto_returns_early_and_wait_idle_at_the_target(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=130, el=25)
        s = c.snapshot()
        assert s["state"] == "moving" and s["moving"] == {"az": True, "el": True}
        assert s["targets"] == {"az": 130, "el": 25}
        await c.wait_idle()
        assert sim.position == pytest.approx((130, 25), abs=0.8)
        assert state(c) == "idle" and c.snapshot()["fault"] is None
        assert c.snapshot()["el"]["value"] == pytest.approx(25, abs=0.8)
    run(scenario, tmp_path)


def test_a_small_step_within_the_tolerance_is_waited_for(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(el=33)
        started = sim.now()
        await c.wait_idle()
        assert sim.now() - started > 0.5
    run(scenario, tmp_path, changes={"motion.tolerance_deg": 1.5})


@pytest.mark.parametrize("text", ["azangle 358", "AZANGLE 358", "elangle 80", " elangle  16"])
def test_raw_moves_obey_the_limits(tmp_path, text):
    async def scenario(c, sim):
        with raises(OutOfLimits):
            await c.raw(text)
        assert moves(sim) == []
    run(scenario, tmp_path)


def test_a_raw_move_is_tracked_like_any_other(tmp_path):
    async def scenario(c, sim):
        assert "Dest Angle:   90" in await c.raw("azangle 90")
        assert c.snapshot()["targets"]["az"] == 90 and state(c) == "moving"
        await c.wait_idle()
        assert sim.position[0] == pytest.approx(90, abs=0.8)
    run(scenario, tmp_path)


@pytest.mark.parametrize("text", ["azangle", "azangle abc", "elangle 20 30", "aznudge",
                                  "elnudge sideways", "azangle 90.5", "ver\r", "azangle\t90"])
def test_malformed_raw_moves_are_refused(tmp_path, text):
    async def scenario(c, sim):
        with raises(ValueError):
            await c.raw(text)
        assert moves(sim) == []
    run(scenario, tmp_path)


def test_nudges_stay_within_the_limits(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.nudge("az", "cw")
        assert state(c) == "moving"
        await c.wait_idle()
        c.configure(Config().update({"limits.el_max": 32.2, "limits.az_min": 82}))
        with raises(OutOfLimits):
            await c.nudge("el", "up")
        with raises(OutOfLimits):
            await c.raw("aznudge ccw")
        assert moves(sim) == ["aznudge cw"]
        await c.raw("elnudge down")
        with raises(ValueError):
            await c.nudge("az", "up")
    run(scenario, tmp_path)


# STOP

def test_stop_retargets_moving_axes_to_where_they_are(tmp_path):
    async def scenario(c, sim):
        place(sim, 152.0, 32.0)
        await positions_known(c)
        sim.set_fault("stall")  # keeps the example exact
        await c.goto(az=200, el=40)
        result = await c.stop()
        assert moves(sim)[-2:] == ["azangle 152", "elangle 32"]
        assert result["held"] == {"az": 152, "el": 32}
        with raises(Stopped):
            await c.wait_idle()
        assert c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=5)


def test_stop_in_motion_comes_to_rest_nearby(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300, el=20)
        await until(lambda: sim.position[0] > 130)
        az, el = sim.position
        await c.stop()
        await until(lambda: state(c) == "idle")
        assert sim.position == pytest.approx((az, el), abs=5)
        assert c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=10)


def test_stop_leaves_an_axis_at_rest_alone(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        assert (await c.stop())["held"] == {}
        assert moves(sim) == []
        await c.goto(az=200)
        await c.stop()
        assert [line.split()[0] for line in moves(sim)] == ["azangle", "azangle"]
    run(scenario, tmp_path)


def test_stop_overtakes_and_drops_what_is_queued(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        queued = [asyncio.ensure_future(c.goto(az=10 + n)) for n in range(5)]
        queued.append(asyncio.ensure_future(c.raw("ver")))
        await asyncio.sleep(0)
        await c.stop()
        sent = len(moves(sim))
        results = await asyncio.gather(*queued, return_exceptions=True)
        assert all(isinstance(result, Stopped) for result in results[1:])
        await until(lambda: state(c) == "idle")
        assert len(moves(sim)) == sent <= 3
        assert sim.position[0] < 150
    run(scenario, tmp_path, speed=5)


def test_the_transport_never_holds_more_than_one_command(tmp_path):
    class Counting(SimTransport):
        highest = 0

        async def command(self, *args, **options):
            self.highest = max(self.highest, 2 if self._lock.locked() else 1)
            return await super().command(*args, **options)

    async def scenario(c, sim):
        calls = [asyncio.ensure_future(c.raw("ver")) for _ in range(10)]
        calls += [asyncio.ensure_future(c.goto(az=100, el=30)) for _ in range(3)]
        for delay, call in enumerate(calls[::2]):  # clients that hang up at any moment
            await asyncio.sleep(0.001 * delay)
            call.cancel()
        await c.stop()
        await asyncio.gather(*calls, return_exceptions=True)
        assert sim.highest == 1
    run(scenario, tmp_path, transport=Counting)


def test_a_stop_goes_through_although_its_caller_is_gone(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        await until(lambda: sim.position[0] > 100)
        call = asyncio.ensure_future(c.stop())
        await asyncio.sleep(0)
        call.cancel()
        await until(lambda: state(c) == "idle")
        assert sim.position[0] < 150
    run(scenario, tmp_path, speed=10)


def test_stop_is_repeated_when_a_character_is_lost(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 42.0)
        await positions_known(c)
        await c.goto(az=300, el=17)
        await until(lambda: sim.position[0] > 110)
        sim.set_fault("lost_character", times=2)
        assert set((await c.stop())["held"]) == {"az", "el"}
        await until(lambda: not any(c.snapshot()["moving"].values()))
        assert sim.position[0] < 180 and sim.position[1] > 22
    run(scenario, tmp_path, speed=5)


def test_a_stop_that_cannot_reach_the_dish_says_it_may_still_move(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        sim.set_fault("no_reply")
        with raises(Unreachable, match="may still be moving"):
            await c.stop()
        assert state(c) == "fault"
        assert "may still be moving" in c.snapshot()["fault"]["message"]
        sim.set_fault("no_reply", False)
        assert "az" in (await c.stop())["held"]  # STOP keeps working in a fault
    run(scenario, tmp_path, speed=50)


def test_stop_without_a_link_ends_in_a_fault(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        sim.set_fault("unplug")
        with raises(Unreachable, match="may still be moving"):
            await c.stop()
        assert c.snapshot()["fault"]["code"] == "unreachable" and state(c) == "offline"
    run(scenario, tmp_path)


@pytest.mark.parametrize("problem", ["no reading", "impossible", "contradictory"])
def test_without_a_trustworthy_reading_no_hold_is_guessed(tmp_path, problem):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(el=36)
        await until(lambda: sim.position[1] > 34)

        contradictory = itertools.cycle([18.0, 43.0])

        async def reading():
            if problem == "no reading":
                raise ProtocolError("garbage")
            return 60.0 if problem == "impossible" else next(contradictory)
        c._dish._sample_el = reading
        with raises(Unreachable, match="elevation could not be stopped"):
            await c.stop()
        assert moves(sim) == ["elangle 36"]
        del c._dish._sample_el
        await c.stop()
        held, true = sim.held_at("el")
        assert held == pytest.approx(true, abs=3)
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_a_stop_outside_the_limits_holds_there(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 42.0)
        await positions_known(c)
        await c.goto(el=30)
        c.configure(Config().update({"limits.el_max": 35}))
        held = (await c.stop())["held"]
        assert 38 <= held["el"] <= 43
    run(scenario, tmp_path, speed=2)


async def wait_on(sim, seconds):
    end = sim.now() + seconds
    await until(lambda: sim.now() > end)


def test_a_stop_that_needs_a_retry_holds_where_the_dish_is(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 43.0)
        await positions_known(c)
        await c.goto(el=17)
        await until(lambda: sim.position[1] < 38)
        sim.set_fault("no_reply")
        stop = asyncio.ensure_future(c.stop())
        await wait_on(sim, 1.5)  # each attempt takes 1 s
        sim.set_fault("no_reply", False)
        await stop
        held, true = sim.held_at("el")
        assert held == pytest.approx(true, abs=3)
        await until(lambda: not any(c.snapshot()["moving"].values()))
        assert sim.position[1] == pytest.approx(true, abs=3)
    run(scenario, tmp_path, speed=5, transport=Recording)


@pytest.mark.parametrize("axis,start,target", [("el", 43, 17), ("az", 20, 300)])
def test_a_stop_after_a_failed_one_holds_where_the_dish_is(tmp_path, axis, start, target):
    async def scenario(c, sim):
        place(sim, *((82.0, start) if axis == "el" else (start, 32.0)))
        await positions_known(c)
        await c.goto(**{axis: target})
        await wait_on(sim, 1)
        sim.set_fault("no_reply")
        with raises(Unreachable):
            await c.stop()
        sim.set_fault("no_reply", False)
        await c.stop()
        held, true = sim.held_at(axis)
        assert held == pytest.approx(true, abs=3)
    run(scenario, tmp_path, speed=10, transport=Recording)


def test_a_stop_after_a_retarget_that_was_not_accepted(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 43.0)
        await positions_known(c)
        await c.goto(el=17)
        await until(lambda: sim.position[1] < 36)
        real = sim._reply
        sim._reply = lambda text, start: (
            "\r\nUnknown command, sorry...\r\r\n\r\r\nGO>" if text == "elangle 40"
            else real(text, start))
        with raises(ProtocolError):
            await c.goto(el=40)
        await until(lambda: sim.position[1] < 25)
        await c.stop()
        held, true = sim.held_at("el")
        assert held == pytest.approx(true, abs=3)
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_an_azimuth_that_cannot_be_held_does_not_keep_elevation_from_it(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300, el=18)
        await until(lambda: sim.position[1] < 28)
        real = c._dish.move_az

        async def fail(deg):
            raise CommandTimeout("lost")
        c._dish.move_az = fail
        with raises(Unreachable, match="azimuth"):
            await c.stop()
        held, true = sim.held_at("el")
        assert held == pytest.approx(true, abs=3) and held > 18
        c._dish.move_az = real
        await c.stop()
        assert sim.held_at("az")[0] == pytest.approx(sim.held_at("az")[1], abs=6)
    run(scenario, tmp_path, speed=10, transport=Recording)


def test_a_dish_already_moving_at_the_start_can_be_stopped(tmp_path):
    async def scenario(c, sim):
        assert state(c) == "moving"
        await until(lambda: c.snapshot()["az"]["available"])
        assert "az" in (await c.stop())["held"]
        assert sim.held_at("az")[0] == pytest.approx(sim.held_at("az")[1], abs=6)
        await until(lambda: state(c) == "idle")
        assert sim.position[0] < 200

    class Turning(Recording):
        async def open(self):
            self._az.target = 340.0
            await super().open()
    run(scenario, tmp_path, speed=5, transport=Turning)


@pytest.mark.parametrize("delay", [0, 0.05, 0.2, 0.5])
@pytest.mark.parametrize("ending", ["stop", "stop twice", "close"])
def test_a_stop_after_a_reconnection_relies_on_new_readings(tmp_path, delay, ending):
    async def scenario(c, sim):
        place(sim, 82.0, 40.0)
        await positions_known(c)
        sim.set_fault("unplug")
        if ending == "stop twice":
            with raises(Unreachable):
                await c.stop()
        await until(lambda: state(c) == "offline")
        place(sim, 200.0, 20.0)
        sim.set_fault("unplug", False)
        await wait_on(sim, delay)
        await (c.close() if ending == "close" else c.stop())
        assert sim.held_at("el")[0] == pytest.approx(20, abs=1)
        assert sim.held_at("az")[0] == pytest.approx(200, abs=1)
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_a_hold_never_uses_a_reading_from_the_connection_before(tmp_path):
    class Flapping(Recording):
        armed = False

        async def command(self, text, *args, **options):
            reply = await super().command(text, *args, **options)
            if self.armed and text == "elev":
                self.armed = False
                self.set_fault("unplug")
                place(self, 82.0, 20.0)
                self.set_fault("unplug", False)
            return reply

    async def scenario(c, sim):
        place(sim, 82.0, 43.0)
        await positions_known(c)
        await c.goto(el=35)
        await wait_on(sim, 0.8)
        sim.armed = True
        with raises(Unreachable):
            await c.stop()
        assert moves(sim) == ["elangle 35"]
        await c.stop()
        assert sim.held_at("el")[0] == pytest.approx(20, abs=1)
    run(scenario, tmp_path, speed=5, transport=Flapping)


def test_a_silent_console_is_not_tried_without_end_after_a_timeout(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        sim.set_fault("no_reply")
        await wait_on(sim, 60)
        faults = [e for e in c.events.recent() if e["kind"] == "fault"]
        assert 1 <= len(faults) <= 3
    run(scenario, tmp_path, speed=100, changes={"motion.timeout_s": 20})


@pytest.mark.parametrize("value", [30.0, 36.0])
def test_a_single_false_reading_after_connecting_is_not_believed(tmp_path, value):
    async def scenario(c, sim):
        await positions_known(c)
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        place(sim, 82.0, 20.0)
        false, real = [value], sim._el_count
        sim._el_count = lambda: el_to_counts(false.pop()) if false else real()
        sim.set_fault("unplug", False)
        await c.stop()
        assert {held for held in moves(sim) if held.startswith("el")} == {"elangle 20"}
        assert not false
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_a_hold_that_was_accepted_too_late_is_not_a_success(tmp_path):
    class Late(Recording):
        delay = 0

        async def command(self, text, *args, **options):
            if self.delay and text.startswith("elangle"):
                await self.sleep(self.delay)
            return await super().command(text, *args, **options)

    async def scenario(c, sim):
        place(sim, 82.0, 44.0)
        await positions_known(c)
        await c.goto(el=17)
        await wait_on(sim, 0.8)
        sim.delay = 1.5
        result = await c.stop()
        assert result["held"] == {} and set(result["unconfirmed"]) == {"el"}
        assert c.snapshot()["notice"] and not c.snapshot()["fault"]
        assert len(moves(sim)) > 2  # the first hold was not taken for granted
    run(scenario, tmp_path, speed=5, transport=Late, patience=1)


def test_travelling_back_to_a_late_hold_is_not_a_success(tmp_path):
    class Late(Recording):
        late = False

        async def command(self, text, *args, **options):
            if self.late and text.startswith("azangle"):
                self.late = False
                await self.sleep(0.4)
            return await super().command(text, *args, **options)

    async def scenario(c, sim):
        place(sim, 300.0, 32.0)
        await positions_known(c)
        await c.goto(az=20)
        await wait_on(sim, 1)
        real = c._dish.read_az

        async def read_late():  # the dish is back at the held place by then
            await sim.sleep(3)
            return await real()
        sim.late = True
        stop = asyncio.ensure_future(c.stop())
        await until(lambda: len(moves(sim)) == 2)
        c._dish.read_az = read_late
        await stop
        held, true = sim.held_at("az")
        assert held == pytest.approx(true, abs=5.5)
    run(scenario, tmp_path, speed=5, transport=Late, patience=1)


def test_a_hold_that_ran_cut_short_at_first_is_repeated_from_a_new_reading(tmp_path):
    class Cut(Recording):
        cut = False

        async def command(self, text, *args, **options):
            if self.cut and text.startswith("azangle"):
                self.cut = False  # as the transport does it when a digit gets lost
                await super().command("azangle 12", *args, **options)
                await self.sleep(0.7)
            return await super().command(text, *args, **options)

    async def scenario(c, sim):
        place(sim, 124.0, 32.0)
        await positions_known(c)
        await c.goto(az=124)
        sim.cut = True
        await c.stop()
        held, true = sim.held_at("az")
        assert held == pytest.approx(true, abs=5.5)
    run(scenario, tmp_path, speed=5, transport=Cut, patience=1)


@pytest.mark.parametrize("axis,start,target,elsewhere", [
    ("az", 200, 300, 10), ("az", 200, 100, 350), ("el", 30, 44, 17), ("el", 30, 17, 44)])
def test_a_dish_on_its_way_elsewhere_is_held_where_it_is_read(tmp_path, axis, start, target,
                                                              elsewhere):
    async def scenario(c, sim):
        place(sim, *((82.0, start) if axis == "el" else (start, 32.0)))
        await positions_known(c)
        await c.goto(**{axis: target})
        (sim._el if axis == "el" else sim._az).target = elsewhere
        await wait_on(sim, 1.2)
        await c.stop()
        held, true = sim.held_at(axis)
        assert held == pytest.approx(true, abs=3 if axis == "el" else 6)
        assert c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_a_dish_that_stands_short_of_its_target_is_held_there(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(el=25)
        await wait_on(sim, 1)
        place(sim, 82.0, 22.7)
        result = await c.stop()
        assert result["held"] | result["unconfirmed"] == {"el": 23}
        assert c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_a_dish_that_polling_keeps_low_is_held_there(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(el=25)
        end = sim.now() + 2.4  # after that the controller waits for silence to read it
        while sim.now() < end:
            await c.raw("adctest 2")
        assert sim.position[1] < 23.7
        assert "el" in (await c.stop())["held"]
        held, true = sim.held_at("el")
        assert held == pytest.approx(true, abs=1.2) and c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=2, transport=Recording)


@pytest.mark.parametrize("blocked,free,target", [("el", "az", 197.0), ("az", "el", 20.0)])
def test_an_axis_held_in_vain_does_not_end_the_telemetry_of_the_other_one(tmp_path, blocked,
                                                                          free, target):
    async def scenario(c, sim):
        place(sim, 82.0, 40.0)
        await positions_known(c)
        motor, other = (sim._el, sim._az) if blocked == "el" else (sim._az, sim._el)
        await c.goto(**{blocked: 30 if blocked == "el" else 150})
        await wait_on(sim, 0.5)
        speeds = motor._speed, motor._gain, motor._creep
        motor._speed = motor._gain = motor._creep = 0.0
        c._axes[blocked].holds = 2
        await until(lambda: state(c) == "fault")
        assert "STOP" in c.snapshot()["fault"]["message"]
        sim.log.clear()
        other.target = target
        await wait_on(sim, 20)
        assert {"adctest 1", "adctest 2", "elev"} <= set(sim.log)
        assert c.snapshot()[free]["value"] == pytest.approx(target, abs=1)
        assert any("moving although" in e["text"] for e in c.events.recent())
        motor._speed, motor._gain, motor._creep = speeds  # it comes free
        await until(lambda: not c.snapshot()["moving"][blocked])
        assert any("moving again" in e["text"] for e in c.events.recent())
    run(scenario, tmp_path, speed=20)


def test_new_limits_hold_an_axis_whose_stop_was_not_accepted(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=340)
        await wait_on(sim, 1)
        real, refusing = sim._reply, [True]
        sim._reply = lambda text, start: (
            "\r\nUnknown command, sorry...\r\r\n\r\r\nGO>"
            if refusing[0] and text.startswith("azangle") else real(text, start))
        with raises(Unreachable):
            await c.stop()
        refusing[0] = False
        place_now = sim.position[0]
        c.configure(Config().update({"limits.az_max": 200}))
        await until(lambda: not c.snapshot()["moving"]["az"])
        assert sim.position[0] < place_now + 30
    run(scenario, tmp_path, speed=5)


def test_waiting_ends_with_an_axis_held_in_vain(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(el=20)
        sim._el._speed = sim._el._gain = sim._el._creep = 0.0
        c._axes["el"].holds = 2
        await until(lambda: state(c) == "fault")
        c.ack_fault()
        await c.goto(az=100)
        with raises(Faulted, match="elevation"):
            await c.wait_idle()
        assert not c.snapshot()["moving"]["az"]
    run(scenario, tmp_path)


def test_waiting_ends_although_the_dish_cannot_be_read(tmp_path):
    async def scenario(c, sim):
        async def garbage():
            raise ProtocolError("garbage")
        c._readers["el"] = garbage
        started = sim.now()
        with raises(Unreachable, match="elevation"):
            await c.wait_idle()
        assert sim.now() - started < 30
    run(scenario, tmp_path, speed=50, changes={"motion.timeout_s": 10})


class Slow(Recording):
    """Every answer takes `delay` longer, or only those to `slow`."""
    delay, slow = 0, ""

    async def command(self, text, *args, **options):
        reply = await super().command(text, *args, **options)
        if self.delay and text.startswith(self.slow):
            await self.sleep(self.delay)
        return reply


async def late_stop(c, sim, az=200):
    """An azimuth that is held, but not confirmed in time."""
    await positions_known(c)
    await c.goto(az=az)
    await wait_on(sim, 0.8)
    sim.delay, sim.slow = 0.5, "azangle"
    result = await c.stop()
    sim.delay = 0
    assert set(result["unconfirmed"]) == {"az"} and result["held"] == {}
    return result["unconfirmed"]["az"]


def test_a_hold_that_is_always_late_is_a_notice_and_no_fault(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 44.0)
        await positions_known(c)
        await c.goto(az=100, el=17)
        await wait_on(sim, 0.8)
        sim.delay, sim.slow = 0.5, "elangle"
        result = await c.stop()
        assert set(result["held"]) == {"az"} and set(result["unconfirmed"]) == {"el"}
        deg = result["unconfirmed"]["el"]
        assert deg == sim.held_at("el")[0]
        s = c.snapshot()
        assert s["fault"] is None and state(c) == "moving"
        assert s["notice"]["code"] == "unconfirmed" and s["notice"]["axes"] == {"el": deg}
        assert s["notice"]["message"] == f"elevation held at {deg} deg, confirmation was late"
        json.dumps(s, allow_nan=False)
        texts = result["message"], *(e["text"] for e in c.events.recent())
        assert sum("confirmation was late" in text for text in texts) >= 2
        assert not any("may still be moving" in text for text in texts)
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


def test_after_a_stop_on_a_slow_link_motion_needs_no_acknowledgement(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=200, el=20)
        await wait_on(sim, 0.8)
        sim.delay = 0.06
        assert "az" in (await c.stop())["unconfirmed"]
        with raises(Busy, match="confirmation was late"):
            await c.goto(az=100)
        with raises(Busy):
            c.acquire("scan")
        c.ack_fault()  # there is none, and it does not clear the notice
        assert c.snapshot()["notice"]
        await until(lambda: state(c) == "idle")
        assert c.snapshot()["notice"] is None and c.snapshot()["fault"] is None
        await c.goto(az=100)
        await c.wait_idle()
    run(scenario, tmp_path, speed=2, transport=Slow, patience=1)


def test_a_notice_stays_until_every_axis_is_at_rest_where_it_was_held(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=200, el=20)
        await wait_on(sim, 0.8)
        sim.delay, sim.slow = 0.5, ""
        assert set((await c.stop())["unconfirmed"]) == {"az", "el"}
        sim.delay = 0
        await until(lambda: not all(c.snapshot()["moving"].values()))
        assert any(c.snapshot()["moving"].values())
        assert set(c.snapshot()["notice"]["axes"]) == {"az", "el"}
        await until(lambda: not any(c.snapshot()["moving"].values()))
        assert c.snapshot()["notice"] is None
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


@pytest.mark.parametrize("trouble,code", [("stall", "stall"), ("wandering", "timeout")])
def test_a_late_hold_that_does_not_end_at_its_place_becomes_a_fault(tmp_path, trouble, code):
    async def scenario(c, sim):
        deg = await late_stop(c, sim)
        if trouble == "stall":
            sim._az.position, sim._az._target = deg - 8.0, deg - 8.0
        while state(c) != "fault":
            if trouble == "wandering" and not c._stopping.task:
                sim._az.target = deg + 40 if sim._az.position < deg + 10 else deg - 40
            await asyncio.sleep(0.002)
        assert c.snapshot()["fault"]["code"] == code
        await until(lambda: not c.snapshot()["moving"]["az"])
        assert c.snapshot()["notice"] is None and state(c) == "fault"
        await wait_on(sim, 1)
        c.ack_fault()
        await c.goto(az=100)
    run(scenario, tmp_path, speed=10, transport=Slow, patience=1, changes={"motion.timeout_s": 5})


@pytest.mark.parametrize("moved", [False, True])
def test_a_notice_outlasts_a_lost_link_until_the_axis_is_seen(tmp_path, moved):
    async def scenario(c, sim):
        deg = await late_stop(c, sim)
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        assert c.snapshot()["notice"]
        place(sim, 300.0 if moved else deg, 32.0)
        sim.set_fault("unplug", False)
        await until(lambda: state(c) in ("idle", "fault"))
        s = c.snapshot()
        assert s["notice"] is None and (s["fault"] is not None) is moved
        assert len(moves(sim)) == 4  # the move and three late holds
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


def test_a_notice_does_not_last_for_ever_if_the_axis_cannot_be_read(tmp_path):
    async def scenario(c, sim):
        await late_stop(c, sim)

        async def garbage():
            raise ProtocolError("garbage")
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        c._readers["az"] = garbage
        sim.set_fault("unplug", False)
        await until(lambda: state(c) == "fault")
        assert c.snapshot()["fault"]["code"] == "timeout" and c.snapshot()["notice"] is None
    run(scenario, tmp_path, speed=20, transport=Slow, patience=1, changes={"motion.timeout_s": 5})


async def both_late(c, sim):
    """Both axes held, neither confirmed in time. Returns where."""
    await positions_known(c)
    await c.goto(az=200, el=20)
    await wait_on(sim, 0.8)
    sim.delay, sim.slow = 0.5, ""
    result = await c.stop()
    sim.delay = 0
    assert set(result["unconfirmed"]) == {"az", "el"}
    return result["unconfirmed"]


async def accepts_motion(c, sim):
    await wait_on(sim, 3)
    c.ack_fault()
    assert c.snapshot()["notice"] is None
    await c.goto(az=100, el=30)
    await c.wait_idle()


@pytest.mark.parametrize("wrong", ["az", "el"])
def test_an_axis_that_rests_elsewhere_does_not_leave_the_other_in_the_notice(tmp_path, wrong):
    async def scenario(c, sim):
        held = await both_late(c, sim)
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        place(sim, held["az"] + 5 * (wrong == "az"), held["el"] + 5 * (wrong == "el"))
        sim.set_fault("unplug", False)
        await until(lambda: c.snapshot()["link"] == "up"
                    and not any(c.snapshot()["moving"].values()))
        assert c.snapshot()["fault"]["code"] == "stall"
        await accepts_motion(c, sim)
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


@pytest.mark.parametrize("wrong", ["az", "el"])
def test_a_stall_without_power_does_not_leave_the_other_axis_in_the_notice(tmp_path, wrong):
    async def scenario(c, sim):
        held = await both_late(c, sim)
        c._power_off = True
        place(sim, held["az"] + 5 * (wrong == "az"), held["el"] + 5 * (wrong == "el"))
        await until(lambda: not any(c.snapshot()["moving"].values()))
        await accepts_motion(c, sim)
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


@pytest.mark.parametrize("unreadable", ["az", "el"])
def test_a_timeout_does_not_leave_the_other_axis_in_the_notice(tmp_path, unreadable):
    async def scenario(c, sim):
        held = await both_late(c, sim)
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        place(sim, held["az"], held["el"])
        real = c._readers[unreadable]

        async def garbage():
            raise ProtocolError("garbage")
        c._readers[unreadable] = garbage
        sim.set_fault("unplug", False)
        await until(lambda: state(c) == "fault")
        assert c.snapshot()["fault"]["code"] == "timeout"
        c._readers[unreadable] = real
        await accepts_motion(c, sim)
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1,
        changes={"motion.timeout_s": 5})


# Axes that may not have been stopped

def unstopped(c):
    return c.snapshot()["unstopped"]


def block(sim, axis, blocked=True):
    motor = sim._az if axis == "az" else sim._el
    if blocked:
        motor.kept = motor._speed, motor._gain, motor._creep
    motor._speed, motor._gain, motor._creep = (0.0, 0.0, 0.0) if blocked else motor.kept


async def hold_in_vain(c, sim, axis="el"):
    """Blocks an axis until it is given up."""
    await positions_known(c)
    await c.goto(**{axis: 20 if axis == "el" else 150})
    await wait_on(sim, 0.8)
    block(sim, axis)
    c._axes[axis].holds = 2
    await until(lambda: axis in unstopped(c) and not c._stopping.task)


async def off():
    pass


POWER = {"power.method": "mqtt", "power.off_topic": "x"}


def test_nothing_is_unstopped_in_ordinary_use(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        assert unstopped(c) == {}
        await c.goto(az=150, el=40)
        await wait_on(sim, 1)
        await c.stop()
        assert unstopped(c) == {} and c.snapshot()["fault"] is None
    run(scenario, tmp_path)


@pytest.mark.parametrize("switch", [False, True])
def test_an_axis_that_could_not_be_held_is_unstopped_until_it_is_seen_at_rest(tmp_path, switch):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        sim.set_fault("no_reply")
        with raises(Unreachable, match="cut the power") as error:
            await c.stop()
        assert ("emergency off" in str(error.value)) is switch
        entry = unstopped(c)["az"]
        assert set(unstopped(c)) == {"az"} and set(entry) == {"reason", "ts"}
        assert isinstance(entry["reason"], str) and abs(entry["ts"] - time.time()) < 5
        json.dumps(c.snapshot(), allow_nan=False)
        c.ack_fault()
        c._enter_fault("stall", "elevation")
        c.ack_fault()
        assert unstopped(c) == {"az": entry}
        sim.set_fault("no_reply", False)
        await until(lambda: unstopped(c) == {})
        assert not c.snapshot()["moving"]["az"]
        assert c.snapshot()["az"]["value"] == pytest.approx(300, abs=1)
    run(scenario, tmp_path, speed=20, power_switch=off if switch else None,
        changes=POWER if switch else None)


def test_an_unstopped_axis_is_cleared_by_a_hold_only_once_it_is_at_rest(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=350)
        sim.set_fault("no_reply")
        with raises(Unreachable):
            await c.stop()
        sim._az.position, sim._az.velocity = 100.0, 25.0
        sim.set_fault("no_reply", False)
        assert "az" in (await c.stop())["held"]
        assert "az" in unstopped(c)
        await until(lambda: not c.snapshot()["moving"]["az"])
        assert unstopped(c) == {}
    run(scenario, tmp_path, speed=5)


def test_a_link_lost_in_motion_leaves_the_moving_axis_unstopped(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300)
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        assert set(unstopped(c)) == {"az"} and "connection" in unstopped(c)["az"]["reason"]
        with raises(Unreachable):
            await c.stop()
        assert set(unstopped(c)) == {"az"}
        c.ack_fault()
        assert set(unstopped(c)) == {"az"}
        sim.set_fault("unplug", False)
        await until(lambda: c.snapshot()["link"] == "up")
        assert "az" in unstopped(c)
        await until(lambda: state(c) == "idle")
        assert unstopped(c) == {}
    run(scenario, tmp_path)


def test_a_stop_that_finds_no_link_marks_what_was_moving(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(el=20)
        sim.set_fault("unplug")
        with raises(Unreachable):
            await c.stop()
        assert set(unstopped(c)) == {"el"} and "connect" in unstopped(c)["el"]["reason"]
    run(scenario, tmp_path)


def test_a_link_lost_at_rest_leaves_nothing_unstopped(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        sim.set_fault("unplug")
        with raises(Unreachable):
            await c.stop()
        assert unstopped(c) == {}
    run(scenario, tmp_path)


def test_an_axis_held_in_vain_is_unstopped_until_a_new_move_arrives(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry = unstopped(c)
        assert set(entry) == {"el"} and "pushing" in entry["el"]["reason"]
        await wait_on(sim, 5)
        await c.stop()  # accepted, and it stands still, but that was so before
        await until(lambda: not c.snapshot()["moving"]["el"])
        await wait_on(sim, 5)
        c.ack_fault()
        await c.goto(az=100)
        await c.wait_idle()
        assert unstopped(c) == entry
        block(sim, "el", False)
        await c.goto(el=40)  # moving away can be the remedy
        assert unstopped(c) == entry
        await c.wait_idle()
        assert unstopped(c) == {}
    run(scenario, tmp_path)


def test_a_lost_link_does_not_clear_an_axis_held_in_vain(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry = unstopped(c)
        sim.set_fault("unplug")
        with raises(Unreachable):
            await c.stop()
        sim.set_fault("unplug", False)
        await until(lambda: c.snapshot()["link"] == "up"
                    and not any(c.snapshot()["moving"].values()))
        await wait_on(sim, 3)
        assert unstopped(c) == entry
    run(scenario, tmp_path)


async def rested(c, sim):
    await until(lambda: not c._stopping.task and not any(c.snapshot()["moving"].values()))
    await wait_on(sim, 2)


def slip(sim, deg):
    """The blocked elevation gives way a little."""
    place(sim, sim.position[0], sim.position[1] + deg)


def test_an_axis_held_in_vain_that_comes_free_needs_a_new_move(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry = unstopped(c)
        block(sim, "el", False)
        await rested(c, sim)
        assert sim.position[1] == pytest.approx(20, abs=0.8)
        assert unstopped(c) == entry  # nobody asked for it to move just then
        c.ack_fault()
        await c.goto(el=30)
        await c.wait_idle()
        assert unstopped(c) == {}
    run(scenario, tmp_path)


def test_a_stop_after_a_slip_does_not_clear_an_axis_held_in_vain(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry = unstopped(c)
        slip(sim, -3)
        result = await c.stop()
        assert "el" in result["held"] | result["unconfirmed"]
        await rested(c, sim)
        assert unstopped(c) == entry
        c.ack_fault()
        slip(sim, -2)
        await wait_on(sim, 5)
        assert unstopped(c) == entry
    run(scenario, tmp_path, speed=10)


def test_a_second_give_up_elsewhere_moves_the_place_it_has_to_leave(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry, first = unstopped(c), sim.position[1]
        c.ack_fault()
        await c.goto(el=40)
        slip(sim, 5)
        c._axes["el"].holds = 2
        await until(lambda: c.snapshot()["fault"] and not c._stopping.task)
        await c.stop()
        await rested(c, sim)
        assert unstopped(c) == entry
        c.ack_fault()
        await c.goto(el=round(first + 5))  # where it stands now, away from the first place
        await rested(c, sim)
        assert unstopped(c) == entry
        block(sim, "el", False)
        await c.goto(el=round(first))  # away from the second place
        await c.wait_idle()
        assert unstopped(c) == {}
    run(scenario, tmp_path, speed=10)


def test_a_new_move_that_jams_on_the_way_does_not_clear_an_axis_held_in_vain(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry = unstopped(c)
        c.ack_fault()
        block(sim, "el", False)
        await c.goto(el=44)
        await until(lambda: sim.position[1] > 36)
        block(sim, "el")
        await until(lambda: c.snapshot()["fault"])  # and it is held where it jammed
        await rested(c, sim)
        assert sim.position[1] < 43 and unstopped(c) == entry
        c.ack_fault()
        block(sim, "el", False)
        await c.goto(el=40)  # well away from where it was held in vain
        await c.wait_idle()
        assert unstopped(c) == {}
    run(scenario, tmp_path, speed=10)


def test_a_move_the_dish_did_not_confirm_does_not_clear_an_axis_held_in_vain(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        entry = unstopped(c)
        c.ack_fault()
        c._axes["el"].begin(35, sim.now(), requested=True)
        slip(sim, 35 - sim.position[1])
        await rested(c, sim)
        assert unstopped(c) == entry
    run(scenario, tmp_path)


def test_two_axes_are_unstopped_and_cleared_on_their_own(tmp_path):
    async def scenario(c, sim):
        await hold_in_vain(c, sim)
        c.ack_fault()
        await c.goto(az=300)
        sim.set_fault("no_reply")
        with raises(Unreachable):
            await c.stop()
        assert set(unstopped(c)) == {"az", "el"} and "pushing" in unstopped(c)["el"]["reason"]
        sim.set_fault("no_reply", False)
        await until(lambda: set(unstopped(c)) == {"el"})
    run(scenario, tmp_path, speed=20)


@pytest.mark.parametrize("works", [False, True])
def test_only_a_confirmed_power_off_clears_what_is_unstopped(tmp_path, works):
    async def scenario(c, sim):
        async def switch():
            if not works:
                raise PowerSwitchFailed("no answer")
            sim.set_fault("unplug")
        c._switch = switch
        await hold_in_vain(c, sim)
        if works:
            await c.emergency_off()
            await until(lambda: state(c) == "offline" and not c._stopping.task)
            assert unstopped(c) == {}  # nor does the lost link set it again
            sim.set_fault("unplug", False)  # the power is back
            await until(lambda: c.snapshot()["link"] == "up"
                        and not any(c.snapshot()["moving"].values()))
            c.ack_fault()
            await c.goto(az=300)
            sim.set_fault("unplug")
            await until(lambda: state(c) == "offline")
            assert set(unstopped(c)) == {"az"}
        else:
            with raises(PowerSwitchFailed):
                await c.emergency_off()
            assert "el" in unstopped(c)
    run(scenario, tmp_path)


def test_a_dish_that_still_answers_after_the_power_off_is_watched_as_before(tmp_path):
    async def scenario(c, sim):
        c._switch = off  # confirms, but switches something else
        await positions_known(c)
        await c.goto(az=300)
        await c.emergency_off()
        await until(lambda: not any(c.snapshot()["moving"].values()))
        c._axes["az"].watch(sim.now())
        sim.set_fault("no_reply")
        with raises(Unreachable):
            await c.stop()
        assert "az" in unstopped(c)
    run(scenario, tmp_path)


def test_a_newer_notice_is_not_cleared_with_the_older_one(tmp_path):
    async def scenario(c, sim):
        first = await late_stop(c, sim, az=300)
        older = c.snapshot()["notice"]
        sim._az.target = 300.0  # it did not stay
        await wait_on(sim, 1)
        sim.delay = 0.5
        second = (await c.stop())["unconfirmed"]["az"]
        sim.delay = 0
        newer = c.snapshot()["notice"]
        assert second > first + 5 and newer["axes"] == {"az": second}
        assert newer["ts"] > older["ts"]
        c._stopping.review_notice()  # as after a reading at rest
        assert c.snapshot()["notice"] == newer
        await until(lambda: state(c) == "idle")
        assert c.snapshot()["notice"] is None
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


def test_a_confirmed_hold_replaces_the_notice(tmp_path):
    async def scenario(c, sim):
        await late_stop(c, sim)
        assert "az" in (await c.stop())["held"]
        assert c.snapshot()["notice"] is None and c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


@pytest.mark.parametrize("cause", ["stall", "timeout", "unexpected_move"])
def test_a_late_hold_does_not_change_the_code_of_the_fault_behind_it(tmp_path, cause):
    async def scenario(c, sim):
        await positions_known(c)
        sim.delay, sim.slow = 0.5, "azangle"
        await c.goto(az=300)
        if cause == "stall":
            sim.set_fault("stall")
        elif cause == "unexpected_move":
            sim.unrequested_move = Move("az", 12, "azangle 12")
        await until(lambda: state(c) == "fault")
        fault = c.snapshot()["fault"]
        assert fault["code"] == cause and "confirmation was late" in fault["message"]
        sim.delay = 0
        await wait_on(sim, 6)
        assert state(c) == "fault"
        with raises(Faulted):
            await c.goto(az=100)
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1, changes={"motion.timeout_s": 5})


def test_a_late_hold_leaves_an_earlier_fault_as_it_is(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=200)
        sim.set_fault("unplug")
        with raises(Unreachable):
            await c.stop()
        fault = c.snapshot()["fault"]
        sim.set_fault("unplug", False)
        await until(lambda: c.snapshot()["link"] == "up")
        sim._az.target = 300.0
        sim.delay, sim.slow = 0.5, "azangle"
        assert "az" in (await c.stop())["unconfirmed"]
        sim.delay = 0
        assert c.snapshot()["fault"] == fault and fault["code"] == "unreachable"
        await until(lambda: c.snapshot()["notice"] is None)
        assert c.snapshot()["fault"] == fault
    run(scenario, tmp_path, speed=5, transport=Slow, patience=1)


def test_a_stop_waits_as_long_as_a_blocking_command_takes(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        blocking = asyncio.ensure_future(c.raw("rfwatch 20"))
        await until(lambda: "rfwatch 20" in sim.log)
        sim._az.target = 300.0
        sim.unrequested_move = Move("az", 300, "azangle 300")
        await until(lambda: c._stopping.task)
        await blocking
        await until(lambda: not c._stopping.task)
        assert sim.held_at("az")[0] == pytest.approx(sim.held_at("az")[1], abs=3)
        assert "could not be stopped" not in c.snapshot()["fault"]["message"]
    run(scenario, tmp_path, speed=10, transport=Recording)


@pytest.mark.parametrize("ending", ["stop", "close"])
@pytest.mark.parametrize("axis,start,target", [("el", 44, 17), ("az", 5, 350)])
def test_a_stop_outlasts_a_silent_console(tmp_path, axis, start, target, ending):
    async def scenario(c, sim):
        place(sim, *((82.0, start) if axis == "el" else (start, 32.0)))
        await positions_known(c)
        await c.goto(**{axis: target})
        await wait_on(sim, 0.5)
        sim.set_fault("no_reply")
        before = len(sim.accepted)
        stop = asyncio.ensure_future(c.close() if ending == "close" else c.stop())
        await wait_on(sim, 3)
        sim.set_fault("no_reply", False)
        await stop
        assert len(sim.accepted) > before
        held, true = sim.held_at(axis)
        assert held == pytest.approx(true, abs=5)
    run(scenario, tmp_path, speed=5, transport=Recording)


def test_the_time_of_a_stop_is_limited(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300, el=20)
        sim.set_fault("no_reply")
        started = sim.now()
        with raises(Unreachable, match="may still be moving"):
            await c.stop()
        assert 8 < sim.now() - started < 25
    run(scenario, tmp_path, speed=20)


def test_a_dish_is_at_rest_only_once_readings_show_it(tmp_path):
    async def scenario(c, sim):
        assert state(c) == "moving" and c.snapshot()["targets"] == {"az": None, "el": None}
        with raises(Busy):
            await c.raw("rfwatch 1")
        await until(lambda: state(c) == "idle")
        assert 1.2 < sim.now() < 8 and moves(sim) == []
        sim.set_fault("unplug")
        await until(lambda: state(c) == "offline")
        sim.set_fault("unplug", False)
        await until(lambda: c.snapshot()["link"] == "up")
        assert state(c) == "moving"
        await until(lambda: state(c) == "idle")
        assert moves(sim) == []
    run(scenario, tmp_path)


@pytest.mark.parametrize("axis,target", [("az", 150.0), ("el", 20.0)])
def test_motion_nobody_asked_for_can_be_stopped(tmp_path, axis, target):
    async def scenario(c, sim):
        await positions_known(c)
        (sim._az if axis == "az" else sim._el).target = target
        await until(lambda: c.snapshot()["moving"][axis])
        assert axis in (await c.stop())["held"]
        assert any("moving although" in e["text"] for e in c.events.recent())
    run(scenario, tmp_path, speed=5)


def turn(sim, rng):
    """Leave the dish somewhere else, sometimes on its way to another place."""
    place(sim, rng.uniform(10, 350), rng.uniform(17, 44))
    if rng.random() < 0.5:
        sim._az.target, sim._el.target = rng.uniform(10, 350), rng.uniform(17, 44)


async def power_cycle(c, sim, rng):
    """The link is lost at rest, and the dish has moved when it is back."""
    sim.set_fault("unplug")
    if rng.random() < 0.7:
        with raises(Unreachable):
            await c.stop()
    else:
        await until(lambda: state(c) == "offline")
    turn(sim, rng)
    sim.set_fault("unplug", False)
    await wait_on(sim, rng.choice([0, 0, 0.05, 0.2, 0.5, 1.5]))


async def poll(c):
    """Serial traffic without a pause, which makes elevation run low."""
    while True:
        with contextlib.suppress(Stopped, LinkDown, CommandTimeout):
            await c.raw("adctest 2")
        await asyncio.sleep(0)


async def soak(c, sim, rng, seconds):
    """Random trouble around stops; what a successful stop promises must hold."""
    end, stops = time.monotonic() + seconds, 0
    while time.monotonic() < end:
        await positions_known(c)
        if rng.random() < 0.3:
            await power_cycle(c, sim, rng)
            result = await c.stop()
            await check_rest(c, sim, result, "power cycle")
            stops += 1
            continue
        gotos = []
        polling = asyncio.ensure_future(poll(c) if rng.random() < 0.3 else asyncio.sleep(0))
        for _ in range(rng.randint(1, 3)):
            target = {"az": rng.randint(5, 355), "el": rng.randint(17, 44)}
            if rng.random() < 0.5:
                del target[rng.choice(["az", "el"])]
            gotos.append(asyncio.ensure_future(c.goto(**target)))
            await wait_on(sim, rng.choice([0, 0.02, 0.5, 1.5]))
            if rng.random() < 0.2:
                gotos[-1].cancel()
        trouble = rng.choice([None, "lost_character", "no_reply", "unplug", "stray"])
        if trouble == "stray":  # both axes are known to be moving, but not where to
            await asyncio.gather(*gotos, return_exceptions=True)
            await c.goto(az=rng.randint(5, 355), el=rng.randint(17, 44))
            await wait_on(sim, rng.uniform(0, 0.2))
        if trouble:
            times = {"times": rng.randint(1, 3)} if trouble == "lost_character" else {}
            sim.set_fault(trouble, **times)
        stop = asyncio.ensure_future(c.stop())
        if trouble == "stray":
            await wait_on(sim, 1)
        else:
            await wait_on(sim, rng.uniform(0, 4))
        sim.set_fault("no_reply", False)
        sim.set_fault("unplug", False)
        while True:
            try:
                result = await stop
                break
            except Unreachable:
                assert trouble == "unplug", sim.log[-20:]  # else it can be read in time
                stop = asyncio.ensure_future(c.stop())
        sim.set_fault("lost_character", False)
        polling.cancel()
        stops += 1
        await check_rest(c, sim, result, trouble, *gotos)
    await positions_known(c)
    if rng.random() < 0.5:
        await power_cycle(c, sim, rng)
    else:
        await c.goto(az=rng.randint(5, 355), el=rng.randint(17, 44))
        await wait_on(sim, rng.uniform(0, 2))
    before = len(sim.accepted)
    await c.close()
    axes = {text[:2] for text, _ in sim.accepted[before:]}
    late = set((c.snapshot()["notice"] or {"axes": ()})["axes"])
    await check_rest(c, sim, {"held": axes - late, "unconfirmed": late}, "close")
    return stops


async def check_rest(c, sim, result, trouble, *gotos):
    """The dish comes to rest where the holds were accepted, or at the held place if they
    were not confirmed in time, without another command."""
    sent, where = len(sim.accepted), dict(zip(("az", "el"), sim.position))
    where |= {axis: sim.held_at(axis)[1] for axis in result["held"]}
    where |= {axis: sim.held_at(axis)[0] for axis in result["unconfirmed"]}
    await asyncio.gather(*gotos, return_exceptions=True)
    if trouble == "close":
        await wait_on(sim, 15)
    else:
        await until(lambda: not any(c.snapshot()["moving"].values()))
    story = trouble, result, where, sim.position, sim.log[-20:]
    assert sim.position[0] == pytest.approx(where["az"], abs=6), story
    assert sim.position[1] == pytest.approx(where["el"], abs=3), story
    assert len(sim.accepted) == sent, story
    if trouble != "close":
        await wait_on(sim, 2)
        c.ack_fault()
        assert c.snapshot()["unstopped"] == {}, story
        await c.goto(az=100 + round(sim.now()) % 100)  # nothing refuses motion for ever


def test_a_successful_stop_holds_the_dish_whatever_went_on_before(tmp_path):
    async def scenario(c, sim):
        assert await soak(c, sim, random.Random(7), 5) >= 3
    run(scenario, tmp_path, speed=20, transport=Recording, patience=1)


# Faults

def test_a_stalled_move_is_held_until_the_next_one(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        sim.set_fault("stall")
        await c.goto(az=120)
        with raises(Faulted):
            await c.wait_idle()
        assert moves(sim)[:2] == ["azangle 120", "azangle 82"]
        fault = c.snapshot()["fault"]
        assert state(c) == "fault" and fault["code"] == "stall" and "azimuth" in fault["message"]
        assert not fault["blocks"]
        sim.set_fault("stall", False)
        await c.goto(az=90)
        assert c.snapshot()["fault"] is None
        await c.wait_idle()
    run(scenario, tmp_path)


def end_low(sim, by, times=math.inf):
    """The next `times` elevation moves end `by` degrees low."""
    real, left = sim._do_elangle, itertools.count(1)

    def low(words, start):
        reply = real(words, start)
        if next(left) <= times:
            sim._el.target = int(words[1]) - by
        return reply
    sim._do_elangle = low


def test_a_move_that_ends_short_is_sent_again(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        end_low(sim, 2.2, times=1)
        await c.goto(el=30)
        await c.wait_idle()
        assert moves(sim) == ["elangle 30"] * 2
        assert sim.position[1] == pytest.approx(30, abs=0.8)
        assert c.snapshot()["fault"] is None and not c.snapshot()["off_target"]
    run(scenario, tmp_path)


def test_a_move_that_stays_short_is_reported_and_stops_nothing(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        end_low(sim, 2.2)
        with c.acquire("tracking") as lease:
            await lease.goto(az=90, el=30)
            await lease.wait_idle()
            s = c.snapshot()
            assert moves(sim) == ["azangle 90"] + ["elangle 30"] * 3
            assert s["fault"] is None and "stays there" in s["off_target"]["el"]["message"]
            await lease.goto(el=35)  # the lease goes on
            assert not c.snapshot()["off_target"]
            await lease.wait_idle()
        assert [e["kind"] for e in c.events.recent()].count("warning") == 2
    run(scenario, tmp_path)


def test_an_axis_left_short_may_still_creep_to_its_target(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        end_low(sim, 2.2)
        await c.goto(el=30)
        await c.wait_idle()
        assert c.snapshot()["off_target"]
        sim._el.target = 30.0
        await until(lambda: not c.snapshot()["off_target"])
        await wait_on(sim, 3)
        assert not any("nobody" in e["text"] for e in c.events.recent())
    run(scenario, tmp_path)


@pytest.mark.parametrize("ending", ["stop", "newer"])
def test_a_move_is_not_repeated_after_a_stop_or_a_newer_one(tmp_path, ending):
    async def scenario(c, sim):
        await positions_known(c)
        end_low(sim, 2.2)
        await c.goto(el=36)
        await until(lambda: len(moves(sim)) == 2)  # the first repetition
        await (c.stop() if ending == "stop" else c.goto(el=25))
        sent = len(moves(sim))
        await wait_on(sim, 15)
        assert "elangle 36" not in moves(sim)[sent:]
    run(scenario, tmp_path)


def test_a_fault_on_one_axis_holds_the_other_one_too(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=100, el=18)
        sim._az._speed = sim._az._gain = 0.0  # only azimuth is blocked
        await until(lambda: state(c) == "fault")
        assert {line.split()[0] for line in moves(sim)[2:]} == {"azangle", "elangle"}
    run(scenario, tmp_path)


def test_a_stalled_elevation_is_held_where_it_is(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        sim.set_fault("stall")
        await c.goto(el=40)
        with raises(Faulted):
            await c.wait_idle()
        assert moves(sim)[:2] == ["elangle 40", "elangle 32"]
        assert c.snapshot()["fault"]["code"] == "stall"
    run(scenario, tmp_path)


def test_a_dish_that_stays_blocked_is_not_retargeted_for_ever(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=200)
        await until(lambda: sim.position[0] > 100)
        sim.set_fault("stall")
        await until(lambda: state(c) == "fault")
        await wait_on(sim, 15)
        sent = len(moves(sim))
        await wait_on(sim, 10)
        assert len(moves(sim)) == sent <= 4
    run(scenario, tmp_path)


def test_a_move_that_takes_too_long_is_held(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=350)
        with raises(Faulted):
            await c.wait_idle()
        assert c.snapshot()["fault"]["code"] == "timeout"
        held, true = sim.held_at("az")  # repeated if it came too late to be sure of it
        assert len(moves(sim)) >= 2 and held == pytest.approx(true, abs=6)
    run(scenario, tmp_path, changes={"motion.timeout_s": 5}, transport=Recording)


def test_a_move_without_an_answer_counts_as_moving(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await until(lambda: c._gate.current is None)  # else a reading would hang instead
        sim.set_fault("no_reply")
        with raises(CommandTimeout):
            await c.goto(az=120)
        assert state(c) == "moving"
        with raises(Busy):
            await c.raw("rfwatch 1")
        sim.set_fault("no_reply", False)
        await c.wait_idle()
        assert sim.position[0] == pytest.approx(120, abs=0.8)
    run(scenario, tmp_path)


def test_a_move_that_was_neither_confirmed_nor_carried_out_is_a_fault(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        real = sim._reply

        def lose(text, start):
            if text != "azangle 120":
                return real(text, start)
            return "\r\nUnknown command, sorry...\r\r\n\r\r\nGO>"
        sim._reply = lose
        with raises(ProtocolError):
            await c.goto(az=120)
        assert state(c) == "moving"
        with raises(Faulted):
            await c.wait_idle()
        fault = c.snapshot()["fault"]
        assert fault["code"] == "stall"
        assert "not confirmed and has not moved" in fault["message"]
        assert set(moves(sim)) == {"azangle 120", "azangle 82"}
    run(scenario, tmp_path)


def test_a_queued_move_that_is_cancelled_does_not_soften_a_stall(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        sim.set_fault("stall")
        await c.goto(az=120)
        reading = asyncio.ensure_future(c.raw("nvramread"))
        await asyncio.sleep(0)
        queued = asyncio.ensure_future(c.goto(az=130))
        await asyncio.sleep(0)
        queued.cancel()
        await reading
        with raises(Faulted, match="before its target of 120"):
            await c.wait_idle()
    run(scenario, tmp_path)


def test_an_axis_held_in_vain_does_not_leave_the_other_one_moving(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 43.0)
        await positions_known(c)
        await c.goto(az=100, el=17)
        c._axes["az"].holds = 2
        sim._az._speed = sim._az._gain = 0.0
        waiting = asyncio.ensure_future(c.wait_idle())
        with raises(Faulted):
            await waiting
        # more than once if the first hold came too late to be sure of it
        assert {line.split()[0] for line in moves(sim)[2:]} == {"elangle"}
        assert c.snapshot()["moving"]["az"] is True  # it may still be pushing
        assert sim.held_at("el")[1] > 20
    run(scenario, tmp_path, transport=Recording)


@pytest.mark.parametrize("switch", [False, True])
def test_an_axis_held_in_vain_still_counts_as_moving_and_can_be_stopped(tmp_path, switch):
    async def off():
        pass

    async def scenario(c, sim):
        place(sim, 82.0, 43.0)
        await positions_known(c)
        await c.goto(el=17)
        await wait_on(sim, 1)
        sim._el._speed = sim._el._gain = 0.0
        sim._el._creep = 0.0
        c._axes["el"].holds = 2
        await until(lambda: state(c) == "fault")
        message = c.snapshot()["fault"]["message"]
        assert "may still be pushing" in message and "cut the power" in message
        assert ("emergency off" in message) is switch
        sent = len(moves(sim))
        await wait_on(sim, 10)
        assert len(moves(sim)) == sent and c.snapshot()["moving"]["el"]
        result = await c.stop()
        assert "el" in result["held"] | result["unconfirmed"]
        assert len(moves(sim)) > sent
    run(scenario, tmp_path, speed=10, power_switch=off, changes={
        "power.method": "mqtt", "power.off_topic": "x"} if switch else None)


def test_holds_the_dish_never_received_do_not_count_as_held_in_vain(tmp_path):
    async def scenario(c, sim):
        place(sim, 82.0, 43.0)
        await positions_known(c)
        await c.goto(el=17)
        await until(lambda: sim.position[1] < 33.2)
        sim.set_fault("stall")
        real = c._dish.move_el

        async def fail(deg):
            raise CommandTimeout("lost")
        c._dish.move_el = fail
        for _ in range(2):
            with raises(Unreachable):
                await c.stop()
        c._dish.move_el = real
        await until(lambda: len(moves(sim)) > 1)
        assert "without success" not in c.snapshot()["fault"]["message"]
        result = await c.stop()
        assert "el" in result["held"] | result["unconfirmed"] or \
            not c.snapshot()["moving"]["el"]
    run(scenario, tmp_path, speed=10)


def test_limits_changed_twice_hold_both_axes(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300, el=43)
        await wait_on(sim, 0.3)
        c.configure(Config().update({"limits.az_max": 200}))
        c.configure(Config().update({"limits.az_max": 200, "limits.el_max": 36}))
        await until(lambda: state(c) == "idle")
        assert sim.position[0] < 200 and sim.position[1] < 37
        assert c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=10)


def test_limits_changed_during_a_goto_apply_to_what_is_not_sent(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        reading = asyncio.ensure_future(c.raw("nvramread"))
        await asyncio.sleep(0)
        move = asyncio.ensure_future(c.goto(az=100, el=40))
        await asyncio.sleep(0)
        c.configure(Config().update({"limits.el_max": 35}))
        with raises(OutOfLimits):
            await move
        await reading
        assert moves(sim) == ["azangle 100"]
    run(scenario, tmp_path, speed=5)


def test_new_limits_hold_an_axis_on_its_way_past_them(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=300, el=20)
        await until(lambda: sim.position[0] > 100)
        c.configure(Config().update({"limits.az_max": 200}))
        with raises(Stopped):
            await c.wait_idle()
        await until(lambda: state(c) == "idle")
        words = [line.split()[0] for line in moves(sim)]
        assert words[:3] == ["azangle", "elangle", "azangle"] and "elangle" not in words[3:]
        assert sim.position[0] < 150 and sim.position[1] == pytest.approx(20, abs=0.8)
        assert c.snapshot()["fault"] is None
        assert any("new limits" in e["text"] for e in c.events.recent())
    run(scenario, tmp_path, speed=10)


def test_a_nudge_does_not_confirm_a_move_of_the_other_axis(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        c._axes["el"].begin(40, sim.now())  # sent, but never answered
        await c.nudge("az", "cw")
        assert c._axes["az"].confirmed and not c._axes["el"].confirmed
    run(scenario, tmp_path)


def test_an_unrequested_move_during_a_hold_is_held_as_well(tmp_path):
    class Late(Recording):
        surprises = 0

        async def command(self, text, *args, **options):
            reply = await super().command(text, *args, **options)
            if self.surprises and text.startswith("azangle"):
                self.surprises -= 1
                self._az.target = 12.0
                self.unrequested_move = Move("az", 12, "azangle 12")
                raise CommandTimeout("the dish runs azangle 12 instead")
            return reply

    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=200)
        sim.surprises = 3
        await c.stop()
        assert c.snapshot()["fault"]["code"] == "unexpected_move"
        assert sim.held_at("az")[0] < 200
        await until(lambda: not any(c.snapshot()["moving"].values()))
        assert sim.position[0] > 60
    run(scenario, tmp_path, speed=10, transport=Late)


def test_a_move_nobody_asked_for_is_held_and_named(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        sim._az.target = 12.0
        sim.unrequested_move = Move("az", 12, "azangle 12")
        await until(lambda: state(c) == "fault")
        assert {line.split()[0] for line in moves(sim)} == {"azangle", "elangle"}
        assert sim.unrequested_move is None
        fault = c.snapshot()["fault"]
        assert fault["code"] == "unexpected_move" and "12" in fault["message"]
        await until(lambda: not any(c.snapshot()["moving"].values()))
        assert sim.position[0] > 60
    run(scenario, tmp_path, speed=10)


# Link

def test_losing_the_link_in_a_move_is_told_and_sends_no_move(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=130)
        sent = len(moves(sim))
        old = c.snapshot()["az"]["ts"]
        sim.set_fault("unplug")
        with raises(LinkDown):
            await c.wait_idle()
        s = c.snapshot()
        assert s["state"] == "offline" and not s["az"]["available"] and s["az"]["ts"] >= old
        sim.set_fault("unplug", False)
        await until(lambda: state(c) == "idle")
        assert c.snapshot()["az"]["value"] == pytest.approx(130, abs=0.8)
        assert len(moves(sim)) == sent
        assert any("moving when the connection" in e["text"] for e in c.events.recent())
    run(scenario, tmp_path)


def test_a_command_queued_before_a_link_loss_does_not_run_after_it(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        blocking = asyncio.ensure_future(c.raw("rfwatch 5"))
        await until(lambda: "rfwatch 5" in sim.log)
        queued = asyncio.ensure_future(c.raw("help"))
        await asyncio.sleep(0)
        sim.set_fault("unplug")
        sim.set_fault("unplug", False)
        results = await asyncio.gather(blocking, queued, return_exceptions=True)
        assert all(isinstance(result, (LinkDown, Stopped)) for result in results)
        assert "help" not in sim.log
    run(scenario, tmp_path)


# Exclusion

def test_blocking_commands_and_motion_exclude_each_other(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.goto(az=120)
        with raises(Busy):
            await c.raw("i2cmax r ndiv")
        await c.wait_idle()
        blocking = asyncio.ensure_future(c.raw("rfwatch 20"))
        await asyncio.sleep(0)
        for refused in (c.goto(az=90), c.nudge("az", "cw"), c.raw("azangle 90")):
            with raises(Busy):
                await refused
        with raises(Busy):
            c.acquire("scan")
        await until(lambda: "rfwatch 20" in sim.log)
        started = sim.now()
        result = await c.stop()
        assert sim.now() - started < 5 and "rfwatch 20" in result["message"]
        await blocking
        await c.goto(az=90)
    run(scenario, tmp_path)


def test_a_stop_does_not_blame_a_blocking_command_that_was_only_queued(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        reading = asyncio.ensure_future(c.raw("nvramread"))
        await asyncio.sleep(0)
        queued = asyncio.ensure_future(c.raw("rfwatch 20"))
        await asyncio.sleep(0)
        assert "rfwatch" not in (await c.stop())["message"]
        with raises(Stopped):
            await queued
        await asyncio.gather(reading, return_exceptions=True)
    run(scenario, tmp_path, speed=5)


def test_a_blocking_command_counts_until_the_console_is_free(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        call = asyncio.ensure_future(c.raw("rfwatch 10"))
        await until(lambda: "rfwatch 10" in sim.log)
        call.cancel()
        await asyncio.sleep(0.01)
        with raises(Busy):
            await c.goto(az=90)
        await until(lambda: c.snapshot()["blocking"] is None)
        await c.goto(az=90)
    run(scenario, tmp_path)


def test_a_finished_blocking_command_does_not_free_the_next_one(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        async def again():
            await until(lambda: c.snapshot()["blocking"] is None)
            return await c.raw("rfwatch 3")
        first = asyncio.ensure_future(c.raw("rfwatch 3"))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(again())
        await first
        await until(lambda: c.snapshot()["blocking"])
        with raises(Busy):
            await c.goto(az=90)
        await second
    run(scenario, tmp_path)


def test_a_lease_excludes_other_clients(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan 1")
        assert state(c) == "scanning" and c.snapshot()["owner"] == "scan 1"
        for refused in (c.goto(az=90), c.nudge("az", "cw"), c.raw("azangle 90"),
                        c.tune(1612, 22000, 2, 0), c.set_lnb(13, False), c.raw("rfwatch 1")):
            with raises(Busy):
                await refused
        with raises(Busy):
            c.acquire("scan 2")
        assert "Firmware" in await c.raw("ver")
        with raises(OutOfLimits):
            await lease.goto(az=358)
        assert await lease.goto(az=100, el=30) == {"az": 100, "el": 30}
        await lease.wait_idle()
        assert await lease.read_az() == pytest.approx(100, abs=0.8)
        assert await lease.read_el() == pytest.approx(30, abs=0.8)
        assert 2100 < await lease.read_rf() < 2900
        lease.release()
        assert state(c) == "idle"
        with raises(LeaseEnded):
            await lease.read_az()
        await c.goto(az=90)
    run(scenario, tmp_path)


def test_a_released_lease_sends_nothing_more(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan")
        move = asyncio.ensure_future(lease.goto(az=100, el=30))
        await until(lambda: "azangle 100" in sim.log)
        lease.release()
        with raises(LeaseEnded):
            await move
        assert moves(sim) == ["azangle 100"]
    run(scenario, tmp_path, speed=5)


def test_a_move_queued_by_the_holder_is_dropped_on_release(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan")
        reads = [asyncio.ensure_future(c.raw("nvramread")) for _ in range(2)]
        await asyncio.sleep(0)
        move = asyncio.ensure_future(lease.goto(az=100))
        await asyncio.sleep(0)
        lease.release()
        with raises(LeaseEnded):
            await move
        await asyncio.gather(*reads)  # other clients are not affected
        assert moves(sim) == []
    run(scenario, tmp_path, speed=5)


def test_telemetry_stays_out_of_the_way_of_a_lease(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan")
        await until(lambda: c._gate.current is None and not c._elevation_poll)
        sim.log.clear()
        for _ in range(60):
            await lease.read_az()
            await lease.read_rf()
        assert sim.log == ["adctest 1", "adctest 2"] * 60
        assert c.snapshot()["az"]["available"]
        assert c.snapshot()["rf"]["value"] == pytest.approx(2145, abs=30)
    run(scenario, tmp_path, speed=10)


def test_lease_readings_are_spaced_while_elevation_moves(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan")
        await lease.goto(el=20)
        start = sim.now()
        for _ in range(4):
            await lease.read_az()
        assert sim.now() - start >= 1.4
    run(scenario, tmp_path, speed=10)


@pytest.mark.parametrize("ending,code", [("stop", "stop"), ("stall", "fault"),
                                         ("unplug", "link")])
def test_stop_fault_and_link_loss_end_a_lease(tmp_path, ending, code):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan")
        await lease.goto(az=200)
        if ending == "stop":
            await c.stop()
        else:
            sim.set_fault(ending)
            with raises((Stopped, Faulted, LinkDown)):
                await lease.wait_idle()
        with raises(LeaseEnded) as error:
            await lease.move_az(100)
        assert error.value.reason == code and c.snapshot()["owner"] is None
        assert "azangle 100" not in sim.log
    run(scenario, tmp_path)


def test_a_stall_is_found_from_the_readings_of_the_holder(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        lease = c.acquire("scan")
        sim.set_fault("stall")
        await lease.goto(az=200)
        with raises(Stopped):
            while True:
                await lease.read_az()
        await until(lambda: state(c) == "fault")
        assert c.snapshot()["fault"]["code"] == "stall"
    run(scenario, tmp_path)


# Raw commands and the unlock

@pytest.mark.parametrize("text", [
    "nvramwrite", "i2cmax w ndiv 1", "iw 1 2 3", "cal", "reset", "spitest", "gps", "lc",
    "loc 1", "scan start", "scan reset", "elevmt 900", "elev 900", "azim 11000",
    "lnbh23 8", "lnbh23 9", "dsqdebug 1", "ir 96 0", "frobnicate", "bsnc", "tune 1 2 3 4",
    "elevwatch 100", "adctest 9", "NVRAMWRITE", "i2cmax r ndiv w"])
def test_what_is_not_a_known_harmless_read_needs_the_unlock(tmp_path, text):
    async def scenario(c, sim):
        with raises(Locked):
            await c.raw(text)
        assert text not in sim.log
    run(scenario, tmp_path)


@pytest.mark.parametrize("text", ["help", "ver", "elev", "azim", "nvramread", "adctest 0",
                                  "lnbh23", "dsqdebug", "scan", "scan dump", "bs",
                                  "i2cmax r cplin", "rfwatch 1", ""])
def test_harmless_reads_need_no_unlock(tmp_path, text):
    async def scenario(c, sim):
        await positions_known(c)
        assert "GO>" in await c.raw(text)
        assert not blocks_console(text) or c.snapshot()["blocking"] is None
    run(scenario, tmp_path)


def test_unlocking_first_backs_up_the_nvram(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.unlock(60)
        (backup,) = tmp_path.glob("nvram-*.txt")
        assert "elevCalibLowAngle           = 26.399999" in backup.read_text()
        assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600
        assert c.snapshot()["unlocked_until"]
        await c.raw("nvramwrite")
        c.lock()
        assert c.snapshot()["unlocked_until"] is None
        with raises(Locked):
            await c.raw("nvramwrite")
    run(scenario, tmp_path)


def test_no_backup_no_unlock(tmp_path):
    async def scenario(c, sim):
        with raises(BackupFailed):
            await c.unlock(60)
        with raises(Locked):
            await c.raw("nvramwrite")
    run(scenario, tmp_path / "missing")


def test_locking_during_the_backup_wins(tmp_path):
    async def scenario(c, sim):
        unlocking = asyncio.ensure_future(c.unlock(60))
        await until(lambda: "nvramread" in sim.log)
        c.lock()
        with raises(Locked):
            await unlocking
        assert c.snapshot()["unlocked_until"] is None
    run(scenario, tmp_path, speed=2)


def test_the_unlock_expires(tmp_path):
    async def scenario(c, sim):
        await c.unlock(0.1)
        await c.raw("lnbh23 3")
        await until(lambda: c.snapshot()["unlocked_until"] is None)
        with raises(Locked):
            await c.raw("lnbh23 8")
        for seconds in (0, -1, math.nan, "5"):
            with raises(ValueError):
                await c.unlock(seconds)
    run(scenario, tmp_path)


def test_unlocked_moves_need_numbers_within_the_limits(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.unlock(300)
        for text in ("azim abc", "elev x", "elevmt", "loc", "loc x"):
            with raises(ValueError):
                await c.raw(text)
        for text in ("azim 14723", "elev 1200", "elev 0"):
            with raises(OutOfLimits):
                await c.raw(text)
        assert moves(sim) == []
        await c.raw("azim 11000")
        await c.wait_idle()
        assert sim.position[0] == pytest.approx(102.4, abs=0.8)
    run(scenario, tmp_path)


def test_a_command_with_an_unknown_target_may_move_both_axes(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)
        await c.unlock(300)
        await c.raw("loc 1")
        assert c.snapshot()["moving"] == {"az": True, "el": True}
        with raises(Busy):
            await c.raw("cal")
        assert set((await c.stop())["held"]) == {"az", "el"}
        await until(lambda: state(c) == "idle")
    run(scenario, tmp_path)


# LNB and receiver

def test_lnb_and_tuning_update_the_state(tmp_path):
    async def scenario(c, sim):
        await c.set_lnb(13, True)
        assert c.snapshot()["lnb_volts"]["value"] == 13 and c.snapshot()["lnb_tone"]["value"]
        await c.tune(1612, 22000, 2, 0)
        await until(lambda: c.snapshot()["lnb_volts"]["value"] == 18)
        with raises(ValueError):
            await c.set_lnb(19, False)
    run(scenario, tmp_path)


# Subscribers and logs

def test_a_slow_subscriber_gets_the_latest_snapshot(tmp_path):
    async def scenario(c, sim):
        slow, fast = c.subscribe(), c.subscribe()
        await anext(slow)
        await anext(fast)
        await c.goto(az=120)
        while (await anext(fast))["state"] != "idle":
            pass
        assert (await anext(slow))["state"] == "idle"
        await slow.aclose()
        await fast.aclose()
    run(scenario, tmp_path)


def test_event_and_console_logs_are_bounded_and_can_be_followed(tmp_path):
    async def scenario(c, sim):
        follower = c.console.follow()
        waiting = asyncio.ensure_future(anext(follower))
        await asyncio.sleep(0)
        await c.raw("ver")
        assert (await waiting)["text"] == "ver"
        assert "Firmware" in (await anext(follower))["text"]
        await follower.aclose()
        texts = [entry["text"] for entry in c.console.recent()]
        assert "adctest 1" not in texts  # telemetry would push out everything else
        for number in range(2000):
            c.events.add("info", str(number))
        assert len(c.events.recent()) <= 500 and c.events.recent()[-1]["text"] == "1999"
    run(scenario, tmp_path)


def test_a_log_can_be_followed_from_a_given_entry(tmp_path):
    async def scenario(c, sim):
        c.events.add("info", "first")
        last = c.events.recent()[-1]["seq"]
        c.events.add("info", "second")
        follower = c.events.follow(last + 1)
        assert (await anext(follower))["text"] == "second"
        await follower.aclose()
    run(scenario, tmp_path)


# Power switch

def test_without_a_power_switch_there_is_no_hard_stop(tmp_path):
    async def scenario(c, sim):
        assert c.snapshot()["hard_stop"] is False
        with raises(NoPowerSwitch):
            await c.emergency_off()
    run(scenario, tmp_path)


def test_emergency_off_uses_the_given_switch_and_ends_everything(tmp_path):
    calls = []

    async def switch():
        calls.append(1)

    async def scenario(c, sim):
        assert c.snapshot()["hard_stop"] is True
        await positions_known(c)
        lease = c.acquire("scan")
        await lease.goto(az=200)
        await c.emergency_off()
        assert calls == [1]
        with raises(LeaseEnded):
            await lease.read_az()
    run(scenario, tmp_path, power_switch=switch,
        changes={"power.method": "mqtt", "power.off_topic": "x"})


def test_emergency_off_is_finished_although_its_caller_is_gone(tmp_path):
    calls = []

    async def switch():
        await asyncio.sleep(0.05)
        calls.append(1)

    async def scenario(c, sim):
        call = asyncio.ensure_future(c.emergency_off())
        await asyncio.sleep(0.01)
        call.cancel()
        await c.close()
        assert calls == [1]
        assert "the power of the dish was switched off" in [
            entry["text"] for entry in c.events.recent()]
    run(scenario, tmp_path, power_switch=switch,
        changes={"power.method": "mqtt", "power.off_topic": "x"})


def test_a_failure_to_switch_off_is_logged_although_its_caller_is_gone(tmp_path):
    async def switch():
        await asyncio.sleep(0.02)
        raise OSError("secret")

    async def scenario(c, sim):
        call = asyncio.ensure_future(c.emergency_off())
        await asyncio.sleep(0.01)
        call.cancel()
        await until(lambda: "not confirmed" in c.events.recent()[-1]["text"])
    run(scenario, tmp_path, power_switch=switch,
        changes={"power.method": "mqtt", "power.off_topic": "x"})


def test_nothing_is_sent_to_move_the_dish_once_its_power_was_cut(tmp_path):
    async def scenario(c, sim):
        await positions_known(c)

        async def switch():
            sim.set_fault("stall")
        c._switch = switch
        await c.goto(az=200)
        await until(lambda: sim.position[0] > 110)
        await c.emergency_off()
        await until(lambda: not c._stopping.task)
        sent = len(moves(sim))
        await until(lambda: state(c) == "idle")
        assert len(moves(sim)) == sent and c.snapshot()["fault"] is None
    run(scenario, tmp_path, speed=10)


def test_a_switch_that_fails_is_reported(tmp_path):
    async def switch():
        raise OSError("broker secret")

    async def scenario(c, sim):
        with raises(PowerSwitchFailed, match="not confirmed") as error:
            await c.emergency_off()
        assert "secret" not in str(error.value)
    run(scenario, tmp_path, power_switch=switch,
        changes={"power.method": "mqtt", "power.off_topic": "x"})
