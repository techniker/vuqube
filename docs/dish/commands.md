# Console commands

All 31 commands of firmware `perosa.h 648`, in `help` order. Marks and sources
[T1], [T2]: see [hardware.md](hardware.md). Replies omit line-end characters and
the closing `GO>`.

**Moves the dish** says whether the command can move it, and in which form.

| Command | Purpose | Moves the dish | Status |
|---|---|---|---|
| `help` | command list | no | verified |
| `ver` | firmware version | no | verified |
| `elev` | read elevation / move to count | only with a count | verified |
| `elevmt` | move and maintain | with a count; plain form unknown | unverified |
| `elevwatch` | sample elevation | no | verified |
| `elangle` | move to elevation angle | yes | verified |
| `azim` | read azimuth / move to count | only with a count | verified |
| `azimwatch` | sample azimuth | no | verified |
| `reset` | reset the system | unknown | unverified, never sent |
| `cal` | calibrate the tilt sensor | unknown | unverified, never sent |
| `rfwatch` | sample the RF level | no | verified |
| `scan` | firmware RF scan | plain form and `dump` no; others unknown | partly verified |
| `elnudge` | small elevation step | yes | verified |
| `aznudge` | small azimuth step | yes | verified |
| `gps` | store the location | unknown | unverified, never sent |
| `loc` | move to a stored location | with 0-2; plain form unknown | unverified |
| `azangle` | move to azimuth angle | yes | verified |
| `ir` | I2C register read | no | syntax verified, no successful read |
| `iw` | I2C register write | unknown | unverified, never sent |
| `nvramwrite` | write NVRAM | unknown | unverified, never sent |
| `nvramread` | print NVRAM | no | verified |
| `spitest` | CPLD access over SPI | unknown | unverified, never sent |
| `adctest` | read an ADC channel | no | verified |
| `i2cmax` | tuner registers | no | read form verified, write never sent |
| `tune` | tune the receiver | no | syntax verified, effect on the tuner not |
| `lnbh23` | LNB supply | no | verified |
| `bs` | start a blind scan | no | syntax verified, no channel found |
| `bsnc` | next blind scan channel | no | verified without a signal |
| `bsend` | end the blind scan | no | verified |
| `dsqdebug` | DiSEqC debug output | no | verified, output never seen |
| `lc` | location calculation | unknown | unverified, never sent |

## Position and motion

### `elev [count]`
- `elev` replies `Current elevation: 0902`, a count, in 20 ms. No side effect.
  Read it only after 0.2 s of silence, see [limits.md](limits.md).
  `position_noargs.txt`
- `elev 920` replies `target: 0920    current: 0889` and moves. It settled at 915,
  and `elev 892` at 887-888. `count_moves.txt`

### `azim [count]`
- `azim` replies `Current heading:      11736 (083 deg.)`. No side effect.
  `position_noargs.txt`
- `azim 11800` replies `target:      11800    current:      11740` and moves. It
  settled within about 4 counts. `count_moves.txt`

### `elangle <deg>`, `azangle <deg>`
- `elangle 36` replies `Dest Angle:   36    Dest Count:        958` and moves in the
  background. `move1.txt`, `elev_motion.txt`
- `azangle 87` replies `Dest Angle:   87    Dest Count:      11560`. `move1.txt`
- Only whole degrees were tried. The form without an argument was not sent.
- Not clamped to the mechanical range: `elangle 12` and `elangle 47` were accepted
  although the dish did not get there. `limits_el.txt`

### `elevwatch <s>`, `azimwatch <s>`
- 20 samples per second, then a summary:
  `00899 [ ] {32.41 deg}` or `11746 [ ] {082 deg}`, and
  `Average: 899.45, SD: 0.83, Max: 901, Min: 899`. `ro1.txt`
- `[*]` appeared in elevation readings during and shortly after moves, `[ ]` at
  rest. Exact meaning unverified. `move1.txt`, `elev_motion.txt`
- Without an argument: `Please specify a duration (in seconds)`.
- `elevwatch 0` returns at once without a reading. `reads.txt`

### `elnudge up|down`, `aznudge cw|ccw`
- Empty reply. The help text says "approx 0.2 deg". One step of each was measured, as
  the change in the average count (`move1.txt`):

  | Step | Change |
  |---|---|
  | `elnudge up` | +8.2 counts, 0.5 deg |
  | `elnudge down` | +0.7 counts, 0.04 deg, in the wrong direction |
  | `aznudge ccw` | +13.3 counts, 0.4 deg |
  | `aznudge cw` | -3.6 counts, 0.1 deg |

- The reading before `elnudge up` may still have been settling after a move, so that
  figure is uncertain. The steps are too inconsistent for positioning.
- The form without an argument was not sent.

### `elevmt`
Help text: "Raise / lower dish to target elevation, and maintain". Never sent,
because it is not known how to end "maintain". Unverified. [T2] reports
`elevmt <count>`, without a clear maintaining effect.

### `loc`
Help text: "Move to stored location (0 to 2)". Never sent. Unverified. NVRAM holds
four locations, see [nvram.md](nvram.md).

### `scan <action>`
- Without an argument: `Please specify an action (dump, reset, fine, center or
  start)`. No movement. `scan_usage.txt`
- `scan dump`: empty reply, no movement. `scan_usage.txt`
- `reset`, `fine`, `center`, `start`: never sent, since they may move the dish to
  unchecked places. Unverified. `stop` is accepted by the related firmware [T2] but
  is not in the usage text here.

## Signal and electronics

### `rfwatch <s>`
`Current rfss:` followed by 20 values per second, such as `2151`. Without an
argument: `Please specify a duration (in seconds)`. `ro1.txt`, `reads.txt`

### `adctest <0-3>`
`Ch2 = 2152`, in about 20 ms. Channels: see [hardware.md](hardware.md). `adc.txt`

### `lnbh23 [0|3|4|8|9|l|h]`
- **Without an argument it only reports the state:**
  `LNB output set to 18 V` and ` Tone output is turned off`. After `lnbh23 0` it
  reported 0 V and the RF level stayed low, so it does not switch anything.
  `lnbh23.txt`
- Setting gives an empty reply. The report afterwards:

  | Argument | Usage text | Reported |
  |---|---|---|
  | `0` | off | 0 V, tone off |
  | `3` | 13 V | 13 V, tone off |
  | `4` | 14 V | 14 V, tone off |
  | `8` | 18 V | 18 V, tone off |
  | `9` | 19 V | **14 V**, tone off |
  | `l` | 13 V with tone | 13 V, tone on |
  | `h` | 18 V with tone | 18 V, tone on |

  The voltage itself was not measured. For `9` the real output is unknown; avoid it.
- Anything else, including `13` and `18`, changes nothing and prints
  `First parameter not {0,3,4,8,9,l,h}.` and the list of options.

### `dsqdebug [1|off]`
- Without an argument: `Diseqc debug is off` or `Diseqc debug is on`.
- `1` turned it on and `off` turned it off again. Setting gives an empty reply.
- `0` is accepted, but was only sent while debug was already off: effect unverified.
- `on`, `show` and `hide` were also sent while it was off, and it stayed off.
- No debug output appeared when the LNB supply was switched. `lnbh23.txt`

### `tune <MHz> <SR kbit/s> <standard> <polarity>`
- Standard: 2 DVB-S, 3 DVB-S2, 6 DSS. Reply:
  `Tuning freq 1612 at 22000 kbits/sec with DVB-S...`. **No lock, signal or error is
  reported.** `receiver.txt`, `dyn.txt`
- Side effect: it sets the LNB supply. Reported by `lnbh23` afterwards:

  | Polarity | Usage text | Reported |
  |---|---|---|
  | 0 | Horizontal/Even/Left/18V | 18 V, tone off |
  | 1 | Vertical/Odd/Right/13V | 13 V, tone off |
  | 2 | Horizontal/Odd/Right/13V with tone | **18 V**, tone on |
  | 3 | Vertical/Odd/Right/13V with tone | 13 V, tone on |

- Whether the frequency is before or after the LNB is unverified. The values tried
  were 1612 and 1100, both in the 950-2150 MHz range after an LNB, so the software
  sends the intermediate frequency.

### `i2cmax r|w ndiv|fdiv|cpwidth|cplin [value]`
- `r ndiv` and `r fdiv`: `I2C read failed` and `N-Divider = 0x0000` after 2 s,
  including after `tune` and during a blind scan. `receiver.txt`
- `r cpwidth` and `r cplin` return 0 at once. `move1.txt`
- `w` was never sent.

### `ir <address> <register>`
- Without arguments: `Please specify device <address> and <register>`. `usage1.txt`
- `ir 96 0`, `ir 192 0`, `ir 0x60 0`, `ir 0xC0 0`: `Read failed` after 2 s. 0x60 is the
  7-bit form of 0xC0, tried as the likely tuner address from general knowledge of
  the MAX2112. Whether numbers are decimal or hex is unknown. `receiver.txt`
- The tilt sensor was not searched for with `ir`: not explored, since `elev` already
  gives a fast reading.
- Do not try addresses at random: on some chips the register byte is itself a
  write. The LNBH23 is one of them (general knowledge, not checked here).

### `bs <MinRF_MHz> <MaxRF_MHz> <SawBW_kHz> <MinSR_BaudKSPS> <MaxSR_BaudKSPS>`
- Without arguments it prints that usage line.
- `bs 1200 1240 40000 20000 30000` replies
  `++Set_LPF() limiting frequency to 40MHz`. It only prepares the scan.
  `blindscan.txt`

### `bsnc`
- Searches for the next channel. Without a signal it blocks the console for 30 s,
  then prints `No more channels`. The reply for a channel that is found is unknown.
- Sent without `bs` it gave no prompt within 17 s. The console worked again when
  next checked. `blindscan.txt`

### `bsend`
Empty reply, also when no scan is running. `blindscan.txt`

## System

### `help`, `ver`
See `help.txt` and `ro1.txt`. `ver` replies
`Firmware: $Id: perosa.h 648 2013-03-24 15:22:28Z rudrava $` and `CPLD: 2`.

### `nvramread`
See [nvram.md](nvram.md).

### `gps`, `lc`
Help texts: "Store terrestrial location" and "Perform location calculation". Never
sent, because no form is known that stores nothing. Unverified.

### `nvramwrite`, `iw`, `cal`, `reset`, `spitest`
Never sent, by decision: they can change the calibration, the configuration or the
CPLD. Help texts: "Writes and prints NVRAM contents.", "Write to an I2C
device+register", "Calibrate tilt sensor", "Reset the system", "Reads/writes CPLD
over SPI, prints results." Unverified.
