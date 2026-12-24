# Troubleshooting

First look at the events at the bottom of the web console and at the log on the Pi:

    systemctl status vuqube
    journalctl -u vuqube -n 50

## The page does not open

- After a start or an update the service needs about 20 s.
- Is it running? `systemctl is-active vuqube`. If not, the log says why.
- Has the Pi a new address? Give it a fixed one in the router.
- The token is refused: show it with `sudo vuqube token`. The simulator has a token of its own.
- After five wrong tokens within a minute, wait a minute. The right token always works.

## A new feature is missing after an update

Copying the files to the Pi is not enough: `sudo deploy/install.sh` puts them to use. Reload the
page afterwards.

## The link is down or silent

- **Down**: the USB device is missing. Check the power of the dish and the cable. The service
  looks for the dish every 2 s and also starts without it.
- **Silent**: the port is there, but the dish does not answer. This is normal for some seconds
  after a blocking command such as a blind scan. Otherwise switch the dish off and on.
- Another program on the port, such as a terminal or `tools/probe.py`, must be closed.

## The dish does not move

| Message | What to do |
|---|---|
| fault | read it and look at the dish. If motion is blocked, press Acknowledge |
| confirmation was late | wait until the dish is seen at rest; it ends by itself |
| the dish is in use | a scan, a lock scan or tracking has control: end it, or wait until the dish is at rest |
| outside the limits | azimuth 5-355, elevation 17-44, or your narrower limits |

**Stopped before its target; it stays there**: the axis ended up to 5 deg off, also after the
move was sent twice more. This is only reported. Tracking, scans and pointing continue, and
nothing has to be acknowledged. The cause is most likely the one described under
[seen in use](dish/limits.md#seen-in-use).

**Stall** means that an axis stopped more than 5 deg before its target: look for an obstacle.
The dish is held there, and what was running ends. The next move clears the message; it has to
be acknowledged only if holding the dish did not work as it should.
**CUT THE POWER** means that a motor may still be pushing. Do that first. After the power was cut
by hand, the banner stays until that axis has made one move of a few degrees.

## A scan shows nothing

- RF level about 850-1200 and very noisy: the LNB has no supply. A scan is refused while the LNB
  is set to 0 V.
- Indoors, the level is about 2120-2210 everywhere, with little structure.
- Set the colour range with "Fit to data".
- A scan that is shifted between two runs: compare two fast scans of one region, then use the
  precise mode.

## Track or Scan and lock is switched off

The note next to the button gives the reason, usually no site or no alignment. See
[which way the dish faces](operation.md#which-way-the-dish-faces).

"Not within reach" is about the pass, not the dish: it stays below 17 deg or in the dead zone
between 355 and 5 deg.

## A lock fails or finds the wrong satellite

- **No peak**: is the view towards the satellite free? Has the dish been moved since the
  alignment? Try the other voltage.
- **Everything is off by the same angle**: align again.
- **The LNB did not take the setting**: nothing has moved. Try again, then set it in the
  Receiver view.
- **Could also be ...**: the beam covers several satellites. Position alone cannot tell them apart.
- The threshold for "locked" is an estimate made without a real signal (`_CLEAR` in
  `vuqube/satlock.py`).

## The satellite search finds nothing

- The Pi needs access to `celestrak.org`. After an error the service waits before it asks again.
- Names are those of CelesTrak: "ISS (ZARYA)". The catalogue number always works.
- Passes are at the wrong time: check the clock with `timedatectl`.

## Starting afresh

Settings only: stop the service, move `/var/lib/vuqube/config.json` away, start it. This makes a
new token. Scans and NVRAM backups stay.
