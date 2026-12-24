# NVRAM

Read with `nvramread`. The reply is headed "Printing current config data from
RAM", so it shows the values in use. Whether they always equal the stored copy is
unverified.

Values before and after all tests were identical: `ro1.txt`, `usage1.txt`,
`nvram_before.txt`, `lnbh23.txt`, `nvram_after.txt`.

| Field | Original value | Meaning |
|---|---|---|
| `satelliteConfig` | 1 | unverified |
| `elevCalibLowAngle` | 26.399999 | unverified; name suggests the lower tilt calibration point |
| `elevCalibHighAngle` | 44.599998 | unverified; name suggests the upper tilt calibration point |
| `storedLocation[0].azimuth` | 11744 | azimuth count, 81.9 deg |
| `storedLocation[0].elevation` | 879 | elevation count, 31.2 deg |
| `storedLocation[0].data` | 0 | unverified |
| `storedLocation[1]` | 11982 / 862 / data 1 | 75.4 deg / 30.2 deg |
| `storedLocation[2]` | 8209 / 1015 / data 1 | 179.1 deg / 39.4 deg |
| `storedLocation[3]` | 3800 / 1000 / data 1 | 300.4 deg / 38.5 deg |
| `locationLat` | 1000 | unverified |
| `locationLong` | 1000 | unverified |

The angles use the conversions in [limits.md](limits.md). That the stored
locations are in the same counts is inferred from their size: entry 0 matched the
position the dish was found in.

**Keep these values for recovery.** `nvramwrite`, `cal` and probably `gps` change
the stored data. Their syntax was deliberately not explored, so there is no tested
way to restore a value.
