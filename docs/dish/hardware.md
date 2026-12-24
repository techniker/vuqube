# Hardware

Marks used in this reference:

- **Verified**: observed on this unit; the capture in `captures/` is named.
- **Unverified**: not observed here. The source is named where there is one.

Sources outside this unit:

- **[T1]** <https://github.com/saveitforparts/Tailgater-Microwave-Imaging>:
  scripts and notes for a 2014 Tailgater, firmware `pragelato.h 704`.
- **[T2]** <https://github.com/GooseThings/ExrtaTailgaterrestrial>,
  `docs/FIRMWARE.md`: black-box notes on the same `pragelato.h 704` firmware.

Both describe a related dish with *different* firmware. Nothing from them counts
as verified here.

## Identity

| Item | Value | Status |
|---|---|---|
| Model | MaxView VuQube | known beforehand, not read from the unit |
| USB | `04d8:000a`, Microchip "CDC RS-232 Emulation Demo", appears as `ttyACM` | verified, `blindscan.txt` |
| Firmware | `perosa.h 648 2013-03-24 15:22:28Z rudrava` | verified, `ro1.txt` |
| CPLD version | 2 | verified, `ro1.txt` |

## Parts

| Part | Evidence | Status |
|---|---|---|
| MCP3204 ADC, 4 channels | named in `help`; `adctest` returns live values | verified, `adc.txt` |
| LNBH23 LNB supply | named in `help`; switching it off drops the RF level from about 2146 to 950 | verified, `lnbh23.txt` |
| MAX2112 tuner | named in `help`; every register read over I2C fails | presence unverified, `receiver.txt` |
| CPLD on SPI | named in `help`; `ver` reports a version | version verified, function unverified |
| Tilt sensor | named in the `cal` help line; elevation and ADC ch0 follow the dish | verified, type unknown, `ch0_vs_elevation.txt` |
| DiSEqC | named in `help` | unverified |
| LNB | original LNB; see below | documented for the model line, not verified on this unit |

Power over the coax F connector at 13-18 V DC, with USB carrying data only, is
reported for the related dish [T1]. Unverified here.

## LNB

Documented, **not verified on this unit**. Read on 2026-12-22.

- VuQube II (MXL023), owner's manual 9111200 issue 10: "Universal 10.7-12.75 GHz".
  <https://fritz-berger.de/media/org/orgb_M/orgid_149/1115813_501_256140.pdf>
- VuQube II data sheet: twin LNB, programmed for Astra 1, 2, 3 and Hotbird.
  <https://www.jacksonsleisure.com/content/pdf/maxview/PD0056__MXL023_REV_1.pdf>
- First VuQube (MXL005): a review received Astra 1, Astra 2 and Hot Bird with it and
  does not name the LNB. The receiver powers it over the coax cable.
  <https://www.techradar.com/reviews/audio-visual/av-accessories/omnisat-mxl005-vuqube-718992/review>

Which of the two models this unit is, is not known. No source names the local
oscillators or the polarisation. The usual meaning of "universal" (general knowledge):
linear polarisation, 9750 MHz below and 10600 MHz above 11700 MHz, the 22 kHz tone for
the upper band, 13 V vertical, 18 V horizontal. This is the default of `lnb.type`.

## ADC channels

| Channel | Meaning | Status |
|---|---|---|
| 0 | Cycles between three levels; two follow elevation, see below | verified, `ch0_vs_elevation.txt` |
| 1 | Azimuth; `azim` count = ch1 x 4 | verified, `dyn.txt`, `limits_az.txt` |
| 2 | RF level, same value as `rfwatch` | verified, `adc.txt`, `dyn.txt` |
| 3 | Read 0 in the one reading taken; meaning unknown | verified reading, `adc.txt` |

Typical ch0 levels at rest, one read every 0.2 s. The third level stays at about
4072. The firmware does not say which level a reading belongs to.

| Elevation target | 17 | 22 | 27 | 32 | 37 | 42 | 45 |
|---|---|---|---|---|---|---|---|
| Level A | 1174 | 1316 | 1460 | 1600 | 1762 | 1913 | 2013 |
| Level B | 2536 | 2371 | 2235 | 2085 | 1929 | 1779 | 1684 |

Which level is A above 37 deg is inferred from the straight-line trend. The
levels meet near 40 deg, so ch0 alone is ambiguous there. Use `elev`.

## RF level

- LNB at 13, 14 or 18 V: about 2116-2209 indoors across all positions visited.
- LNB off: about 830-1215, much noisier. A level this low means the LNB has no
  supply. Verified, `lnbh23.txt`.
- What the indoor variation of the level comes from is unknown.
