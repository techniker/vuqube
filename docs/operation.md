# Operation

The web console runs on the service itself, by default at port 8080. Sign in with the access
token. `docs/install.md` tells how to get it. To try everything without a dish, run
`vuqube serve --sim`.

## Stopping the dish

- **STOP** is on every page. The Escape key does the same. It is sent at once, also while a
  field is being edited, a scan runs or a fault is shown. It ends a scan, which can be resumed.
- The dish coasts about 4 deg in azimuth before it holds. The line below the header says what
  is being held.
- STOP is not safety-rated. It needs the service, the USB link and a console of the dish that
  answers. If the line says that STOP was refused or not confirmed, cut the power.
- A **hard stop** exists only if a power switch is set under Config, Power switch. Without one,
  pull the plug. Have a power switch before you operate the dish unattended.

**CUT THE POWER** appears when an axis may still be driven. With a power switch, the banner has
the button "Emergency off". After the power was cut by hand, an axis that was held in vain keeps
the banner until one move of that axis has arrived. Acknowledge the fault, then move the axis a
few degrees.

A **fault** ends what is running. It blocks motion until you press Acknowledge, except after a
stall or a timeout with the dish safely held: then the next move clears it. A **notice** ends by
itself. An axis that ends up to 5 deg off its target is sent there twice more; if that does not
help, it is reported and everything continues.

## Reading the display

- The dish frame counts **clockwise** from the coax connector. The compass frame is
  derived from it: `compass = (heading offset + dish) mod 360`. The switch above the azimuth
  ring selects the frame, and every azimuth names its frame. Until the dish is aligned, the
  compass frame cannot be relied on.
- Hatched areas are outside the limits, by default azimuth 5 to 355 and elevation 17 to 44 deg.
- Green is where the dish points, amber is its target.
- A grey value is old or could not be read; its age is next to it. LINK LOST means that the
  browser has no connection to the service. The dish may still be moving then.

## Operate

Enter an azimuth, an elevation or both and press "Move the dish". A click on the ring or the arc
fills in the field, but does not move anything. The dish takes whole degrees. Nudges are uneven,
about 0.1 to 0.5 deg, so do not use them for positioning.

With a motion sensor, "Real orientation, measured" shows how the dish stands by the sensor, next to
the elevation the dish reports itself. A growing difference means that one of the two is wrong.

## Sky scans

1. Drag over the map, type a region, or select the full reachable sky. Regions are in the dish
   frame.
2. Choose the mode. **Fast** reads while the dish sweeps; it goes 1 deg beyond the region
   where the limits allow, so that every row is complete. **Precise** stops at every point and
   suits small regions.
3. Check the estimated time and press "Start scan". The map fills row by row.

Pause lets the current move finish. A scan that was paused, stopped or interrupted by a restart
continues at its first unfinished row, and only when you press Resume.

On the map, the cursor shows the position and the reading. Click a position, then press "Point
the dish here". By keyboard, the arrow keys move the cursor (with Shift by 10 deg) and Enter
picks. "Low" and "High" set the range of the colours, "Fit to data" sets it to the 1st to 99th
percentile. A map can be saved as PNG with its axes, and the points as CSV.

## Which way the dish faces

A lock and tracking need the position of the site and the alignment.

**With a motion sensor** on the dish there is nothing to do: it gives the position, and a lock or
tracking begins with an orientation run, in which the dish turns through its whole range for
about a minute. Keep the area clear. See [IMU](imu.md), also for placing the unit.

**Without one**, enter latitude and longitude (Config, Site) and align by hand. Repeat that
whenever the dish has been placed, moved or turned. There are two ways. If a sensor is connected
but should not be used, set `orientation.source` to `manual`. If it is **not mounted on the unit
yet**, switch it off as well (`imu.enabled`): moving a loose sensor looks as if the unit was moved,
and ends tracking.

**With a satellite**, outdoors, exact enough to receive:

1. In the Scan view, start the alignment scan under Satellite scan.
2. Continue with step 2 of the next section.

**With a phone compass**, also indoors, to within 5 to 10 deg. This is enough to watch the dish
follow a satellite, but not to receive one:

1. Move the dish to azimuth 180 and wait until it stops.
2. Stand behind it and point the phone the way the dish faces. Keep some distance: metal and
   motors disturb the compass.
3. Heading offset = compass reading - 180. Add 360 if the result is below 0. With the dish at
   another azimuth, subtract that instead of 180.
4. Under Config, Orientation, enter the heading offset, switch on "Aligned" and save.

## Satellite scans

They need the site. After the dish has been placed or moved, align it first:

1. Start the alignment scan.
2. Press "Find peaks in the shown scan".
3. Choose a peak and the satellite you know it to be, and press "Work out the alignment".
4. Check the proposed heading offset and elevation correction, then save them.

From then on a satellite scan covers a band around the arc, and peaks are listed with the
satellites near them. These are candidates: they are matched by position only.

## TV satellites

Satellites, TV satellites, needs the site and the alignment. If one is
missing, the view says so and leads to the place where it is set.

1. Select a satellite in the list. Those out of reach are grey, with the reason.
2. Leave the LNB voltage and the tone on "Automatic", or choose them. The line below shows
   what automatic means for this satellite. Your own choice wins, and the receiver is tuned
   to match it if it can be.
3. Press "Scan and lock". The LNB and the receiver are set first. If the LNB does not report
   the wanted state, nothing moves. The dish then scans a small area around the expected position,
   points at the peak nearest to it and watches the RF level.

"Locked" means that the dish points at a peak and the level stands out from the background. The
satellite is identified by its position only. "Could also be" names others that the beam covers:
if the chosen satellite is silent, the peak may be one of theirs.
"Signal lost" means that the level fell and the dish still points there. A lock does not reserve
the dish: any other movement ends it, and so does a change of the LNB. The receiver does not confirm reception. Cancel ends the search, Release ends a lock.

## Tracking satellites

Most low orbit satellites do not transmit in Ku band. Tracking points the
dish, but does not promise a signal.

1. Under Satellites, Tracking, search by name or catalogue number, or choose a group. The orbital
   data comes from CelesTrak; its age is shown, and predictions from old data are less accurate.
2. Select a satellite. The passes of the next 24 hours are listed with the time within reach. The
   sky plot shows the chosen pass in the compass frame, with the part within reach in bold.
3. Press "Track". The dish moves to the starting point at once, waits for the pass and follows the
   part within reach. The panel shows the countdown, the predicted and the actual position and the
   pointing error. "Stop tracking" ends it.

Times are in the local time of the browser. Operate shows the satellite as a white circle.
STOP ends a lock scan and tracking. Neither starts again by itself, nor after a restart.

## Receiver

The LNB supply is shown as it was set; the dish does not measure it. The tuner of the dish this
was developed with has never answered. "Ask the tuner" tries again. The dish does not report
whether a tuning command led to a lock.

## Config

All parameters are here. Fields that are wrong are marked, and then nothing is saved. Changed
fields are saved together. Stored secrets are never shown: leave the field empty to keep one.
Changing the MQTT broker while a password is stored needs the password in the same step.
Serial link, listen address and listen port take effect after a restart of the service.

## Service

The raw console sends one command at a time; the limits apply there too. Commands that write to
the dish need the service unlock, which first saves the NVRAM and ends after a set time. Wrong
values in the NVRAM can lose the factory calibration. See `docs/dish/` for the commands.
