"""Send console commands to the dish and print the raw replies.

Standard library only, so it can be fed to the Pi without installing anything:

    ssh PI 'timeout 60 python3 - ver "adctest 1"' < tools/probe.py | tee capture.txt

The firmware keeps only the first byte of each USB packet, so every character
is sent alone and the next one waits for its echo.

--log FILE writes on the machine that runs the script. Over ssh that is the Pi, so
use tee there, as above, to leave no file behind.
"""
import argparse
import os
import select
import sys
import termios
import time
import tty

FORBIDDEN = {"nvramwrite", "iw", "cal", "reset"}
PROMPT = b"GO>"


class ProbeError(Exception):
    pass


def refusal(command):
    """Return why a command must not be sent, or None if it may be."""
    word = (command.split() or [""])[0].lower()
    if word in FORBIDDEN:
        return f"{word} can damage the calibration or configuration"
    if not command.isascii() or not command.isprintable():
        return "only printable ASCII is allowed"
    return None


class Dish:
    def __init__(self, port):
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        self.command("")  # clear any partial line

    def read_until(self, token, timeout):
        data = b""
        end = time.monotonic() + timeout
        while token not in data:
            left = end - time.monotonic()
            if left <= 0:
                raise ProbeError(f"no {token!r} within {timeout:g} s, got {data!r}")
            if select.select([self.fd], [], [], left)[0]:
                data += os.read(self.fd, 4096)
        return data

    def command(self, text, timeout=15):
        reason = refusal(text)
        if reason:
            raise ProbeError(f"refused {text!r}: {reason}")
        for char in text.encode():
            os.write(self.fd, bytes([char]))
            self.read_until(bytes([char]), 2)
        os.write(self.fd, b"\r")
        reply = self.read_until(PROMPT, timeout)
        while select.select([self.fd], [], [], 0.01)[0]:  # line end after the prompt
            reply += os.read(self.fd, 4096)
        return reply


def main():
    parser = argparse.ArgumentParser(description="Send console commands to the dish.")
    parser.add_argument("--port", default="/dev/ttyACM0")
    parser.add_argument("--timeout", type=float, default=15, help="seconds to wait for each reply")
    parser.add_argument("--log", metavar="FILE", help="also append the output to FILE")
    parser.add_argument("commands", nargs="+", metavar="CMD")
    args = parser.parse_args()
    for command in args.commands:
        reason = refusal(command)
        if reason:
            print(f"refused {command!r}: {reason}", file=sys.stderr)
            return 2
    try:
        dish = Dish(args.port)
        for command in args.commands:
            start = time.monotonic()
            reply = dish.command(command, args.timeout)
            text = f"=== {command!r} [{time.monotonic() - start:.2f}s]\n{reply.decode('latin-1')!r}"
            print(text, flush=True)
            if args.log:
                with open(args.log, "a") as log:
                    print(text, file=log)
    except (OSError, ProbeError) as error:
        print(f"{args.port}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
