# Satellite scans

A satellite scan looks for the geostationary satellites, which stand on a fixed
arc in the southern sky (northern sky south of the equator).

## Before you start

- The dish stands level, outdoors, with a free view towards the arc.
- The LNB is powered. For a satellite scan of the whole arc you set it yourself, while a lock sets
  it for you. Voltage and tone select polarisation and band, so which satellites show up, and how
  strongly, depends on them.
- `site.latitude` and `site.longitude` are set (degrees, north and east positive).

## Align

Alignment tells the service which way the dish faces. Repeat it whenever the dish
has been placed or moved.

1. Set `orientation.aligned` to false if the dish has moved since the last
   alignment.
2. Get the plan. Unaligned, its region is every azimuth at the elevations of the
   arc.
3. Scan that region and look at the peaks.
4. Name one peak: choose it and the orbital position of the satellite you believe
   it is. This needs knowledge from elsewhere, for instance which satellite you
   usually receive and roughly in which direction it is.
5. The service proposes `orientation.heading_offset` and `orientation.el_offset`.
   Save them together with `orientation.aligned`.

A wrong choice in step 4 gives a wrong alignment that still looks plausible.
Check it: evaluate the same scan again, and several other peaks should now have
candidates where real satellites are. If only the chosen one has, try another
satellite or another peak.

## Run

With an alignment, the plan covers only the arc: `satscan.band_deg` on each side,
within the limits. It also lists the satellites within and out of the dish's
reach (elevation 17 to 44 degrees, azimuth 5 to 355). If the arc crosses the end
of the azimuth travel, the region spans nearly the whole circle.

The scan itself is an ordinary sky scan with the `scan.*` settings, and is paused,
resumed and cancelled like one.

## Read

- **Peaks** are sorted by strength. `level` is the height above the background,
  `snr` that height in units of the noise. `satscan.min_snr` sets the threshold.
- **Azimuth and elevation** of a peak are dish angles.
  Compass azimuth = heading offset + dish azimuth (mod 360).
  Dish elevation = true elevation + elevation correction.
- **Candidates** are the listed satellites within `satscan.beam_deg` of the peak,
  nearest first. They are matched by position only, never by what is received.
  Satellites close together cannot be told apart and are all listed.
- **A peak without a candidate** may be a satellite that is not in the list,
  a reflection, a local transmitter or a warm object.
- **Missing satellites** may be too weak, outside the received band or
  polarisation, out of reach, or hidden behind an obstacle. Two close ones can
  appear as one peak.
- **Channels** are not listed: the tuner does not respond.

## The satellite list

`vuqube/satellites.json` holds names and longitudes (east positive) of well-known
positions over Europe and North America. It may be out of date. To change it,
copy it to `satellites.json` in the data directory and edit the copy, which then
replaces the shipped one.

### Reference transponders

An entry can name one transponder, from which a lock sets the LNB and the receiver:

    {"name": "Astra 1 (19.2E)", "longitude": 19.2,
     "transponder": {"mhz": 11493.75, "pol": "H", "symbol_rate": 21998, "standard": "DVB-S2"}}

`pol` is H, V, L or R, `symbol_rate` is in kbit/s as `tune` takes it, `standard` is DVB-S,
DVB-S2 or DSS. Lists without transponders keep working. An invalid entry makes the service
use the shipped list and say so. Transponders change; source and date are in the file.
An older copy of your own has none: add them to have the receiver tuned.

`lnb.type` says which LNB is fitted. Setting it switches nothing.

| `lnb.type` | Band | Local oscillator | Tone |
|---|---|---|---|
| `universal` (default) | 10700-11700 / 11700-12750 MHz | 9750 / 10600 MHz | off / on |
| `us_circular` | 12200-12700 MHz | 11250 MHz | off |

13 V is for V or R, 18 V for H or L. The receiver gets the intermediate frequency, the
transponder minus the local oscillator. That `tune` expects this is an assumption.
Without a transponder: 18 V and the band most used for TV; the receiver is not tuned.
