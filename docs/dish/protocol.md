# Console protocol

Sources and marks: see [hardware.md](hardware.md).

## Link

- USB CDC serial port. A line setting is not needed; [T1] uses 9600 8N1.
- **Only the first byte of each USB packet is accepted.** Send one character,
  wait for its echo, then send the next. End with CR. Verified, all captures.
- No backspace [T1]. Send a bare CR first to clear a partial line; the leftover
  text may answer `Unknown command, sorry...`. Verified, `help.txt`.
- A reply ends with `GO>` followed by `\r\r\n`. Line ends are mixed: `\r\n` and
  `\r\r\n`. Verified.
- Watch commands redraw in place with `ESC[<n>D`. Verified.
- `help <command>` ignores the argument and prints the whole list. Verified,
  `ro1.txt`.

## Timing

| Operation | Time | Capture |
|---|---|---|
| `adctest`, `elev`, `azim`, `lnbh23` | about 0.02 s | `position_noargs.txt`, `reads.txt` |
| `tune`, `bs`, `bsend` | 0.05-0.2 s | `receiver.txt`, `blindscan.txt` |
| `*watch <s>` | `s` seconds, 20 samples per second | `reads.txt` |
| failing I2C read (`ir`, `i2cmax r ndiv/fdiv`) | 2.0 s | `receiver.txt` |
| `bsnc` | **30.0 s** when nothing is found | `blindscan.txt` |

The console accepts nothing until the running command has finished. A stop or
retarget cannot get through during `bsnc`, a watch command or a failing I2C read.
**Never start `bsnc` while an axis is moving.**

## Moves

`azangle`, `elangle`, `azim <count>` and `elev <count>` return at once and the
move continues in the background. A new target replaces the current one. There is
no stop command. Verified, `dyn.txt`, `elev_motion.txt`, `count_moves.txt`.

No completion message was seen after a move. The related firmware prints
`Stopped at El: N` at any time after `elev <count>` or `azim <count>` [T2]. Not
seen here (`count_moves.txt`), but a parser should tolerate it.

## Missing and invalid arguments

On the related firmware a missing or non-numeric number is taken as **0 and
executed**, and nothing is clamped to the mechanical range [T2]. Unverified here,
because testing it would mean an uncontrolled move. Always send an explicit,
range-checked number with `azangle`, `elangle`, `elevmt`, `loc`, `azim` and
`elev`. The plain forms of `azim` and `elev` are safe reads (verified).

## Probing by hand

`tools/probe.py` sends commands and prints the raw replies. It uses only the
standard library, so it can be fed to the Pi over ssh:

    ssh PI 'timeout 60 python3 - ver "adctest 1"' < tools/probe.py | tee capture.txt

`--log FILE` also appends the output to a file on the machine running the script; over
ssh that is the Pi, so use `tee` there. It refuses `nvramwrite`, `iw`, `cal` and `reset` before opening the port. It does
**not** check motion limits.
