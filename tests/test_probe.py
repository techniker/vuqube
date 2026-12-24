import os
import pty
import subprocess
import sys
import threading
import tty
from pathlib import Path

import pytest

PROBE = Path(__file__).parent.parent / "tools" / "probe.py"
NO_PORT = "/nonexistent/port"


def run(*args):
    return subprocess.run(
        [sys.executable, str(PROBE), "--port", NO_PORT, *args],
        capture_output=True, text=True, timeout=10,
    )


@pytest.mark.parametrize("command", [
    "nvramwrite", "iw", "cal", "reset",
    "iw 8 1 2", "  RESET ", "\tcal", "ver\riw 8 1 2", "ver\niw", "vér",
])
def test_refuses_before_opening_the_port(command):
    result = run("ver", command)
    assert result.returncode == 2
    assert "refused" in result.stderr
    assert NO_PORT not in result.stderr  # the port was never touched


@pytest.mark.parametrize("command", ["ver", "ir", "help cal", ""])
def test_allowed_commands_reach_the_port(command):
    result = run(command)
    assert result.returncode == 1
    assert NO_PORT in result.stderr


@pytest.fixture
def fake_dish():
    """A pseudo-terminal that echoes like the dish and answers every CR."""
    master, slave = pty.openpty()
    tty.setraw(slave)

    def serve():
        while True:
            try:
                data = os.read(master, 1)
            except OSError:
                return
            os.write(master, b"\r\nhello\r\nGO>\r\r\n" if data == b"\r" else data)

    threading.Thread(target=serve, daemon=True).start()
    yield os.ttyname(slave)
    os.close(slave)
    os.close(master)


def probe(cwd, port, *args):
    return subprocess.run([sys.executable, str(PROBE), "--port", port, *args],
                          capture_output=True, text=True, timeout=10, cwd=cwd)


def test_log_appends_the_printed_output(tmp_path, fake_dish):
    log = tmp_path / "log.txt"
    log.write_text("earlier\n")
    result = probe(tmp_path, fake_dish, "--log", str(log), "ver")
    assert result.returncode == 0, result.stderr
    assert "hello" in result.stdout
    assert log.read_text() == "earlier\n" + result.stdout


def test_without_log_no_file_is_left(tmp_path, fake_dish):
    result = probe(tmp_path, fake_dish, "ver")
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


def test_refused_command_creates_no_log(tmp_path):
    result = probe(tmp_path, NO_PORT, "--log", "log.txt", "cal")
    assert result.returncode == 2
    assert list(tmp_path.iterdir()) == []
