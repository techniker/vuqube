"""SerialTransport against a pseudo-terminal that behaves like the dish console."""
import asyncio
import os
import re
import select
import threading
import time

import pytest

from vuqube import transport as transport_module
from vuqube.driver import Dish
from vuqube.protocol import az_to_counts
from vuqube.transport import CommandTimeout, LinkDown, SerialTransport

PROMPT = "\r\r\nGO>\r\r\n"
VERSION = "\r\nFirmware: $Id: perosa.h 648 $\r\r\nCPLD: 2\r\r\n" + PROMPT
UNKNOWN = "\r\nUnknown command, sorry...\r\r\n" + PROMPT


ECHO_TIMEOUT, RESYNC_TIMEOUT = transport_module.ECHO_TIMEOUT, transport_module.RESYNC_TIMEOUT


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    monkeypatch.setattr(transport_module, "ECHO_TIMEOUT", 0.2)
    monkeypatch.setattr(transport_module, "RESYNC_TIMEOUT", 0.3)


class PtyDish:
    """Keeps only the first byte of each write, echoes it, answers a line on CR."""

    def __init__(self, link, typed=""):
        self.link = link
        self.lines = []         # completed lines, "" for a bare CR
        self.times = []         # when each line was completed
        self.received = b""
        self.ignore = []        # positions whose character is lost, once per entry
        self.deaf_from = None   # everything from this position on is lost, CR too
        self.stream = {}        # line -> seconds of output before its reply
        self.mute = set()       # positions whose character is kept but not echoed, once
        self.pace = 0           # seconds before each echo
        self.slow = {}          # line -> seconds before its reply
        self.plug(typed)

    def plug(self, typed=""):
        self.master, self.slave = os.openpty()
        if os.path.lexists(self.link):
            os.unlink(self.link)
        os.symlink(os.ttyname(self.slave), self.link)
        self.received = b""
        self.line = typed
        self.running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def unplug(self):
        self.running = False
        self.thread.join()
        os.close(self.master)
        os.close(self.slave)

    def _serve(self):
        while self.running:
            if not select.select([self.master], [], [], 0.01)[0]:
                continue
            char = os.read(self.master, 1024)[:1].decode()
            time.sleep(self.pace)
            self.received += char.encode()
            if self.deaf_from is not None and len(self.line) >= self.deaf_from:
                continue
            if char == "\r":
                line, self.line = self.line, ""
                self.lines.append(line)
                self.times.append(time.monotonic())
                end = time.monotonic() + self.slow.get(line, 0)
                while self.running and time.monotonic() < end:
                    time.sleep(0.005)
                end = time.monotonic() + self.stream.get(line, 0)
                while self.running and time.monotonic() < end:
                    os.write(self.master, b"2151 ")
                    time.sleep(0.01)
                if self.running:
                    os.write(self.master, self.reply(line).encode())
                continue
            position = len(self.line)
            if position in self.ignore:
                self.ignore.remove(position)
                continue
            self.line += char
            if position in self.mute:
                self.mute.discard(position)
                continue
            os.write(self.master, char.encode())

    def reply(self, line):
        if line == "":
            return PROMPT
        if line == "ver":
            return VERSION
        if line == "bsnc":
            return "\r\n\r\nNo more channels\r\n" + PROMPT
        if match := re.fullmatch(r"adctest (\d)", line):
            return f"\r\nCh{match[1]} = 2152\r\n" + PROMPT
        if match := re.fullmatch(r"(az|el)angle (\d*)", line):
            deg = int(match[2] or 0)
            count = az_to_counts(deg) if match[1] == "az" else round(364.4 + 16.496 * deg)
            return f"\r\nDest Angle:{deg:5}    Dest Count:{count:11}\r\r\n" + PROMPT
        return UNKNOWN


def run(tmp_path, scenario, typed="", **options):
    """Run `scenario(transport, dish)` with an open transport."""
    async def main():
        dish = PtyDish(str(tmp_path / "dish"), typed)
        transport = SerialTransport(dish.link, reconnect_s=0.05, **options)
        await transport.open()
        try:
            await asyncio.wait_for(scenario(transport, dish), 10)
        finally:
            await transport.close()
            if dish.running:
                dish.unplug()
    asyncio.run(main())


async def until(condition):
    while not condition():
        await asyncio.sleep(0.01)


def test_command_returns_the_reply_up_to_the_prompt(tmp_path):
    async def scenario(transport, dish):
        assert transport.connected
        assert await transport.command("ver") == VERSION[:VERSION.index("GO>") + 3]
        assert (await transport.command("adctest 2")).startswith("\r\nCh2 = 2152")
        assert dish.lines == ["", "ver", "adctest 2"]
    run(tmp_path, scenario)


def test_connecting_sends_only_cr(tmp_path):
    async def scenario(transport, dish):
        assert set(dish.received) == {ord("\r")}
    run(tmp_path, scenario)


def test_missing_echo_times_out_and_the_next_command_works(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [1]
        with pytest.raises(CommandTimeout):
            await transport.command("ver")
        assert await transport.command("ver") == VERSION[:-3]
        assert dish.lines[1:] == ["v", "", "ver"]
    run(tmp_path, scenario)


@pytest.mark.parametrize("fault", ["ignore", "mute"])
@pytest.mark.parametrize("position", [6, 7])
def test_an_interrupted_move_never_runs_without_its_argument(tmp_path, fault, position):
    async def scenario(transport, dish):
        setattr(dish, fault, [position] if fault == "ignore" else {position})
        with pytest.raises(CommandTimeout):
            await transport.command("azangle 82")
        await transport.command("ver")
        ran = [line for line in dish.lines if line.startswith("azangle")]
        assert ran in ([], ["azangle 82"], ["azangle82"])
    run(tmp_path, scenario)


def moves(dish):
    return [line for line in dish.lines if "angle" in line]


def test_a_cut_short_move_is_corrected_before_a_newer_one(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [10]
        driver = Dish(transport)
        older = asyncio.create_task(driver.move_az(170))
        await asyncio.sleep(0.1)
        newer = asyncio.create_task(driver.move_az(82))
        assert (await older)[0] == 170 and (await newer)[0] == 82
        assert moves(dish) == ["azangle 17", "azangle 170", "azangle 82"]
        assert transport.unrequested_move is None
    run(tmp_path, scenario)


def test_a_cut_short_move_is_corrected_after_cancellation(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [9]
        task = asyncio.create_task(Dish(transport).move_az(82))
        await asyncio.sleep(0.1)
        task.cancel()
        await transport.command("ver")
        assert task.cancelled()
        assert moves(dish) == ["azangle 8", "azangle 82"]
        assert transport.unrequested_move is None
    run(tmp_path, scenario)


def test_a_second_cut_short_attempt_names_the_target_the_dish_has(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [9, 9]
        with pytest.raises(CommandTimeout, match="azangle 8 instead of azangle 82"):
            await Dish(transport).move_az(82)
        assert moves(dish) == ["azangle 8", "azangle 8"]
        assert transport.unrequested_move[:2] == ("az", 8)
        transport.unrequested_move = None
        await transport.command("ver")
        assert transport.unrequested_move is None
    run(tmp_path, scenario)


def test_a_lost_echo_delays_a_queued_stop_by_less_than_a_second(tmp_path, monkeypatch):
    monkeypatch.setattr(transport_module, "ECHO_TIMEOUT", ECHO_TIMEOUT)
    monkeypatch.setattr(transport_module, "RESYNC_TIMEOUT", RESYNC_TIMEOUT)

    async def scenario(transport, dish):
        dish.ignore = [10]
        start = time.monotonic()
        await asyncio.gather(transport.command("azangle 170"), transport.command("azangle 82"))
        assert moves(dish) == ["azangle 17", "azangle 170", "azangle 82"]
        assert dish.times[-1] - start < 1
    run(tmp_path, scenario)


def test_a_digit_lost_twice_does_not_leave_a_move_without_its_argument(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [8, 8]
        with pytest.raises(CommandTimeout):
            await transport.command("azangle 82")
        await transport.command("ver")
        assert moves(dish) == ["azangle 2"]
        assert transport.unrequested_move[:2] == ("az", 2)
    run(tmp_path, scenario)


def test_a_wrong_target_is_reported_when_the_link_is_lost_before_the_correction(
        tmp_path, monkeypatch):
    async def scenario(transport, dish):
        dish.ignore = [9]
        take, calls = transport._take_idle_output, []

        def fail_the_second_time():
            calls.append(1)
            if len(calls) == 2:
                raise OSError("gone")
            take()
        monkeypatch.setattr(transport, "_take_idle_output", fail_the_second_time)
        with pytest.raises(LinkDown):
            await transport.command("azangle 82")
        assert moves(dish) == ["azangle 8"]
        assert transport.unrequested_move[:2] == ("az", 8)
    run(tmp_path, scenario)


def test_waiting_for_silence_ends_with_the_timeout(tmp_path):
    async def scenario(transport, dish):
        async def chatter():
            while True:
                os.write(dish.master, b".")
                await asyncio.sleep(0.01)
        noise = asyncio.create_task(chatter())
        start = time.monotonic()
        with pytest.raises(CommandTimeout):
            await asyncio.wait_for(transport.command("elev", timeout=0.3, quiet=0.2), 2)
        assert time.monotonic() - start < 1
        assert "elev" not in dish.lines
        noise.cancel()
    run(tmp_path, scenario)


def test_a_wrong_target_is_reported_when_the_link_is_lost_during_the_correction(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [9]
        task = asyncio.create_task(transport.command("azangle 82"))
        await until(lambda: moves(dish))
        dish.pace = 0.05
        await until(lambda: dish.line == "az")
        dish.unplug()
        with pytest.raises(LinkDown):
            await task
        assert transport.unrequested_move[:2] == ("az", 8)
    run(tmp_path, scenario)


def test_output_that_arrives_between_echoes_is_shown(tmp_path):
    seen = []

    async def scenario(transport, dish):
        dish.pace = 0.05
        task = asyncio.create_task(transport.command("ver"))
        await until(lambda: dish.line == "v")
        os.write(dish.master, b"\r\nnotification\r\n")
        assert "CPLD" in await task
        assert any("notification" in text for way, text in seen if way == "rx")
    run(tmp_path, scenario, on_console=lambda *entry: seen.append(entry))


def test_a_wrong_move_heard_only_later_is_reported_not_corrected(tmp_path):
    seen = []

    async def scenario(transport, dish):
        dish.ignore = [9]
        dish.slow = {"elangle 3": 0.6}
        with pytest.raises(CommandTimeout):
            await Dish(transport).move_el(32)
        assert transport.unrequested_move is None  # nothing heard yet
        assert "CPLD" in await transport.command("ver")
        assert transport.unrequested_move[:2] == ("el", 3)
        assert moves(dish) == ["elangle 3"]
        assert any(way == "rx" and "Dest Angle:    3" in text for way, text in seen)
    run(tmp_path, scenario, on_console=lambda *entry: seen.append(entry))


def test_what_a_failed_resynchronisation_heard_is_kept(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [9]
        dish.stream = {"": 2}  # the CR after the cut-short line never settles
        with pytest.raises(CommandTimeout) as error:
            await transport.command("azangle 82")
        assert "Dest Angle:    8" in error.value.reply
        assert transport.unrequested_move[:2] == ("az", 8)
        assert moves(dish) == ["azangle 8"]
    run(tmp_path, scenario)


@pytest.mark.parametrize("typed,move", [("elangle 3", ("el", 3)), ("azangle 17", ("az", 17)),
                                        ("elangle ", ("el", 0)), ("adct", None)])
def test_a_half_typed_line_found_on_connecting_is_reported(tmp_path, typed, move):
    async def scenario(transport, dish):
        assert transport.connected
        assert (transport.unrequested_move and transport.unrequested_move[:2]) == move
        assert set(dish.received) == {ord("\r")}
        assert dish.lines[0] == typed and moves(dish) in ([], [typed])
    run(tmp_path, scenario, typed=typed)


def test_a_line_left_open_at_a_replug_is_reported(tmp_path):
    async def scenario(transport, dish):
        dish.unplug()
        await until(lambda: not transport.connected)
        dish.plug("azangle 3")
        await until(lambda: transport.unrequested_move)
        assert transport.unrequested_move[:2] == ("az", 3)
        assert moves(dish) == ["azangle 3"]
    run(tmp_path, scenario)


def test_characters_typed_to_complete_a_move_are_shown(tmp_path):
    seen = []

    async def scenario(transport, dish):
        seen.clear()
        dish.ignore = [8]
        await transport.command("azangle 82")
        assert moves(dish) == ["azangle 2", "azangle 82"]
        sent = [text for way, text in seen if way == "tx"]
        assert sent[:3] == ["azangle 82", "2", "\r"] and sent[-1] == "azangle 82"
    run(tmp_path, scenario, on_console=lambda *entry: seen.append(entry))


def test_a_single_digit_is_not_dropped_from_a_move(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [8]
        with pytest.raises(CommandTimeout):
            await transport.command("azangle 7")
        assert moves(dish) == ["azangle 7"]
    run(tmp_path, scenario)


def test_a_stream_of_output_does_not_outlast_the_timeout(tmp_path):
    async def scenario(transport, dish):
        dish.stream = {"ver": 3}
        start = time.monotonic()
        with pytest.raises(CommandTimeout):
            await transport.command("ver", timeout=0.3)
        assert time.monotonic() - start < 1.2
    run(tmp_path, scenario)


def test_closing_does_not_wait_for_a_stream_of_output(tmp_path):
    async def scenario(transport, dish):
        dish.stream = {"ver": 5}
        waiting = asyncio.create_task(transport.command("ver"))
        await until(lambda: "ver" in dish.lines)
        start = time.monotonic()
        await transport.close()
        assert time.monotonic() - start < 0.5
        with pytest.raises(LinkDown):
            await waiting
    run(tmp_path, scenario)


@pytest.mark.parametrize("pace,ignore,expected", [
    (0.15, [], ["azangle 82"]),
    (0.02, [9], ["azangle 8", "azangle 82"]),
])
def test_closing_never_leaves_a_half_typed_move(tmp_path, pace, ignore, expected):
    async def scenario(transport, dish):
        dish.pace, dish.ignore = pace, ignore
        move = asyncio.create_task(transport.command("azangle 82"))
        await until(lambda: dish.received.endswith(b"az"))
        await transport.close()
        await asyncio.gather(move, return_exceptions=True)
        await until(lambda: moves(dish) == expected)
        await asyncio.sleep(0.05)
        assert dish.line == ""
    run(tmp_path, scenario)


def test_closing_ends_a_line_that_was_given_up_earlier(tmp_path):
    async def scenario(transport, dish):
        dish.deaf_from = 9
        with pytest.raises(CommandTimeout):
            await transport.command("azangle 82")
        assert dish.line == "azangle 8"
        dish.deaf_from = None
        await transport.close()
        assert dish.line == ""
        assert transport.unrequested_move[:2] == ("az", 8)
    run(tmp_path, scenario)


def test_an_abandoned_reply_is_not_taken_for_the_next_one(tmp_path):
    async def scenario(transport, dish):
        dish.slow = {"adctest 1": 0.7}
        with pytest.raises(CommandTimeout):
            await transport.command("adctest 1", timeout=0.1)
        with pytest.raises(CommandTimeout):  # still busy: nothing is sent
            await transport.command("ver", timeout=0.05)
        assert "ver" not in dish.lines
        for _ in range(3):
            assert "Ch2 = " in await transport.command("adctest 2")
            assert "CPLD" in await transport.command("ver")
    run(tmp_path, scenario)


def test_time_a_command_is_known_to_take_is_added_to_the_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(transport_module, "block_seconds",
                        lambda text: 0.5 if text == "bsnc" else 0)

    async def scenario(transport, dish):
        dish.slow = {"bsnc": 0.4}
        assert "No more channels" in await transport.command("bsnc", timeout=0.2)
    run(tmp_path, scenario)


@pytest.mark.parametrize("text", ["ver\r", "ver\n", "a\x1b[D", "grün", "\t", "x" * 65])
def test_unsafe_text_is_rejected_before_anything_is_sent(tmp_path, text):
    async def scenario(transport, dish):
        with pytest.raises(ValueError):
            await transport.command(text)
        assert dish.lines == [""]
    run(tmp_path, scenario)


def test_commands_run_in_the_order_they_were_given(tmp_path):
    async def scenario(transport, dish):
        texts = [f"adctest {n % 4}" for n in range(12)]
        replies = await asyncio.gather(*map(transport.command, texts))
        assert dish.lines[1:] == texts
        assert [reply[2:5] for reply in replies] == [f"Ch{n % 4}" for n in range(12)]
    run(tmp_path, scenario)


def test_a_cancelled_command_finishes_before_the_next_one(tmp_path):
    async def scenario(transport, dish):
        dish.slow = {"adctest 1": 0.2}
        dish.pace = 0.02
        running = asyncio.create_task(transport.command("adctest 1"))
        queued = asyncio.create_task(transport.command("adctest 3"))
        await until(lambda: dish.received.endswith(b"adc"))
        running.cancel()
        queued.cancel()
        assert "Ch2 = " in await transport.command("adctest 2")
        assert dish.lines[1:] == ["adctest 1", "adctest 2"]
        assert running.cancelled() and queued.cancelled()
    run(tmp_path, scenario)


def test_a_cancelled_command_can_be_waited_for(tmp_path):
    async def scenario(transport, dish):
        dish.slow["ver"] = 0.2
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(transport.command("ver"), 0.05)
        assert time.monotonic() - started < 0.15
        await transport.finished()
        assert time.monotonic() - started >= 0.2 and dish.lines[-1] == "ver"
    run(tmp_path, scenario)


def test_unplugging_fails_running_and_queued_commands_without_replay(tmp_path):
    async def scenario(transport, dish):
        dish.slow = {"adctest 1": 5}
        commands = [asyncio.create_task(transport.command(text))
                    for text in ("adctest 1", "azangle 82", "ver")]
        await until(lambda: "adctest 1" in dish.lines)
        dish.unplug()
        results = await asyncio.gather(*commands, return_exceptions=True)
        assert [type(result) for result in results] == [LinkDown] * 3
        assert not transport.connected
        with pytest.raises(LinkDown):
            await transport.command("ver")
        before = transport.connection
        dish.lines.clear()
        dish.plug()
        await until(lambda: transport.connected)
        assert transport.connection == before + 1
        assert set(dish.received) == {ord("\r")}
        assert "CPLD" in await transport.command("ver")
        assert set(dish.lines) == {"", "ver"}
    run(tmp_path, scenario)


def test_unplugging_is_noticed_without_a_command(tmp_path):
    async def scenario(transport, dish):
        dish.unplug()
        await until(lambda: not transport.connected)
    run(tmp_path, scenario)


def test_a_console_that_never_settles_does_not_hold_the_worker(tmp_path):
    async def scenario(transport, dish):
        dish.ignore = [0]
        dish.reply = lambda line: "\r\nnoise\r\n" + PROMPT
        with pytest.raises(CommandTimeout):
            await transport.command("ver", timeout=0.2)
        with pytest.raises(CommandTimeout):
            await transport.command("ver", timeout=0.2)
        assert "ver" not in dish.lines
    run(tmp_path, scenario)


def test_a_missing_port_is_retried(tmp_path):
    async def main():
        link = str(tmp_path / "dish")
        transport = SerialTransport(link, reconnect_s=0.05)
        await transport.open()
        assert not transport.connected
        with pytest.raises(LinkDown):
            await transport.command("ver")
        dish = PtyDish(link)
        await asyncio.wait_for(until(lambda: transport.connected), 5)
        await transport.close()
        assert not transport.connected
        dish.unplug()
    asyncio.run(main())


def test_closing_ends_a_long_wait_but_not_a_half_typed_line(tmp_path):
    async def scenario(transport, dish):
        dish.slow = {"adctest 1": 5}
        dish.pace = 0.02
        waiting = asyncio.create_task(transport.command("adctest 1"))
        await until(lambda: dish.received.endswith(b"adc"))
        start = time.monotonic()
        await transport.close()
        assert time.monotonic() - start < 1
        assert dish.lines[-1] == "adctest 1"
        with pytest.raises(LinkDown):
            await waiting
        with pytest.raises(LinkDown):
            await transport.command("ver")
    run(tmp_path, scenario)


def test_quiet_leaves_the_line_silent_before_the_command(tmp_path):
    async def scenario(transport, dish):
        await asyncio.gather(transport.command("adctest 1"),
                             transport.command("ver", quiet=0.2))
        assert dish.lines[1:] == ["adctest 1", "ver"]
        assert dish.times[2] - dish.times[1] >= 0.2
        await asyncio.sleep(0.25)  # already silent long enough: no further wait
        start = time.monotonic()
        await transport.command("ver", quiet=0.2)
        assert time.monotonic() - start < 0.15
    run(tmp_path, scenario)


def test_console_shows_each_command_and_reply_on_the_loop_thread(tmp_path):
    seen = []

    async def scenario(transport, dish):
        seen.clear()
        await transport.command("ver")
        assert [entry[:2] for entry in seen] == [("tx", "ver"), ("rx", VERSION[:-3])]
        assert {entry[2] for entry in seen} == {threading.get_ident()}
    run(tmp_path, scenario, on_console=lambda direction, text:
        seen.append((direction, text, threading.get_ident())))


def test_the_dish_is_preferred_by_its_usb_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(transport_module, "BY_ID", str(tmp_path))
    find = transport_module.find_port
    assert find("/dev/ttyACM0") == "/dev/ttyACM0"
    (tmp_path / "usb-Other_GNSS-if00").touch()
    assert find("/dev/ttyACM0") == "/dev/ttyACM0"
    dish = tmp_path / "usb-Microchip_Technology_Inc._CDC_RS-232_Emulation_Demo-if00"
    dish.touch()
    assert find("/dev/ttyACM0") == str(dish)
    assert find("/dev/serial/by-id/chosen") == "/dev/serial/by-id/chosen"
    (tmp_path / "usb-Microchip_Technology_Inc._CDC_RS-232_Emulation_Demo_2-if00").touch()
    assert find("/dev/ttyACM0") == "/dev/ttyACM0"
