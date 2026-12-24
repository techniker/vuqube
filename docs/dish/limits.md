# Position, travel and motion

Verified on this unit, indoors, on 2026-12-22, unless marked otherwise.

## Conversions

| Axis | Conversion | Fit error | Data |
|---|---|---|---|
| Azimuth | `count = 14723 - 36.361 x deg` | 0.5 count | 74 `azangle` replies, 5-355 deg |
| Elevation | `count = 364.4 + 16.496 x deg` | 0.3 count | `elangle` replies, 17-45 deg |
| Elevation | `deg = 0.06067 x count - 22.136` | 0.005 deg | `elevwatch` readings, 638-1054 counts |

One count is about 0.03 deg in azimuth and 0.06 deg in elevation. The degrees
printed by `azim` and `azimwatch` are whole numbers, rounded up.

Angles increase **clockwise**, seen from above: from 90 to 180 deg the compass of a sensor on
the reflector turned clockwise, and `aznudge ccw` lowers the angle. [T1] says
counter-clockwise, which is wrong for this unit. Zero is at the coax connector, according
to [T1]; unverified here.

## Confirmed travel

| Axis | Confirmed range | Capture |
|---|---|---|
| Azimuth | 5 to 355 deg, no stop met; not tested beyond | `limits_az.txt` |
| Elevation | **17 to 45 deg** | `limits_el.txt` |

Elevation stopped following outside that range.

**Upper end**, measured in silence (`limits_el_upper_quiet.txt`): after each target,
2.5 s without serial traffic, then the median of five spaced `elev` reads.

| Target | 37 | 42 | 44 | 46 | 48 |
|---|---|---|---|---|---|
| Reading | 37.4 | 42.3 | 44.0 | 45.0 | 45.0 |

46 and 48 deg gave the same 1107 counts, so the dish is held at about 45.0 deg. It is
not an effect of polling. The script accepted 46 because it was only just within its
1 deg tolerance; the identical reading at 48 shows that it had already stopped there.
Earlier runs with more serial traffic showed the same stop at 1111-1116 counts,
45.3-45.6 deg (`limits_el.txt`). `elangle 45` was reached in both full moves to it
(`elev_motion.txt`, `ch0_vs_elevation.txt`).

The software limit is therefore **44 deg**. Stopping during an upward move can still
overshoot onto the stop, by up to about 1 deg from there.

**Lower end** (`limits_el.txt`): sent to 12 deg, the reading stayed at about
607 counts (14.7 deg). This was measured while polling, so the exact angle is less
certain. 17 deg was reached.

In both cases retargeting to an angle that had been reached brought the dish back.
The usual 5-70 deg for the related dish [T1] does **not** apply here.

A look at the dish showed that nothing blocks it in elevation. Whether
the mechanism or the firmware sets the stops is unknown. The two tilt levels on ADC
ch0 still changed in a straight line at 17 and 45 deg (`ch0_vs_elevation.txt`), so
nothing points to a saturated sensor inside the confirmed range.

## Speed and stopping

| | Azimuth | Elevation |
|---|---|---|
| Speed | about 25 deg/s | about 7.5 deg/s, 3-4 deg/s on the last few degrees |
| 5 deg step until settled | 1.2-1.7 s | 2.0-2.2 s |
| Accuracy of `*angle` moves | within 14 counts, 0.4 deg | within 9 counts, 0.6 deg |
| Overshoot after retargeting to the current position | about 4 deg | about 2.2 deg going up, 0.9 deg going down |

Captures: `dyn.txt`, `limits_az.txt`, `limits_el.txt`, `elev_motion.txt`. Each
overshoot figure comes from a single stop.

## Reading elevation

`elev` without an argument returns the elevation count in about 20 ms, against 1 s
for `elevwatch 1`. **Serial traffic disturbs the elevation reading.** The effect
grows towards low elevation (`elev_load.txt`):

| Elevation | `elev` every 0.2 s | `elev` without a pause | after 1 s of constant `adctest` |
|---|---|---|---|
| 17 deg | 641 | 642-691 | 775 (8 deg too high) |
| 25 deg | 772 | 772-811 | 828 |
| 32 deg | 892 | 896-913 | 945 |
| 42 deg | 1057 | 1055-1072 | 1066 |

Rules that follow:

- Leave 0.2 s of silence before reading elevation. At 0.1 s intervals, readings at
  32 deg were within 5 counts.
- Do not poll constantly **while elevation is moving**. The firmware steers by the
  same disturbed reading: with constant polling the dish was 25-48 counts
  (1.5-3 deg) low 4 s into the move. After polling stopped it crept back,
  completely in one of three trials within the 1.2 s observed.
- Ignore the first samples of `elevwatch`; they still contain the disturbance.
- Single samples at rest occasionally read 3-5 counts high. Use a median.

Azimuth and RF level can be polled constantly. No such effect was seen on them.

## Measured with the driver

On the Pi Zero, `driver_check.txt`:

| | Result |
|---|---|
| Azimuth and RF pair, 100 times | median 39 ms, 95 % within 41 ms, longest 50 ms |
| CPU load while reading pairs without a pause | 85 % |
| Elevation reading at rest (three samples) | 0.63 s; 0.84 s for the first after connecting |
| Elevation straight after 4 s of constant polling, at 32 deg | same value as at rest, 0.63 s |
| Azimuth moves 82-90-82 deg | started after about 0.12 s, settled 0.26 and 0.18 deg from the target |
| Longest wait for the echo of a character, 3189 characters | 6 ms |

Reading pairs without a pause leaves little of the CPU for anything else.

## Seen in use

On 2026-12-22 six elevation moves on the real dish ended low and were reported as faults. The
usual tolerance is 0.8 deg.

| Target | 18 | 17 | 23 | 20 | 30 | 30 |
|---|---|---|---|---|---|---|
| Reading | 17.0 | 16.1 | 22.0 | 19.1 | 29.2 | 27.8 |

Likely cause, not proven: serial traffic during a move makes elevation end up to 3 deg low, see
above. In `captures/elev_load.txt` the same command sent again brought it to its target.
The software therefore sends such a move again, up to twice and with less traffic, and then
carries on.
