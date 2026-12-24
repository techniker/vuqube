# IMU

## The sensor

An Xsens MTi-G-710, or the older MTi-G, fixed to the dish tells which way the unit faces, how it
leans and where it stands. It is optional: without one everything works with the values entered
by hand. The sensor only measures; plugging it in or out never moves the dish.

### Fitting and connecting

- `imu.place` says what the sensor is fixed to: the reflector, the turntable, or the part that
  stands still. The x axis printed on it should point where the dish looks; on the base, in the
  direction of the coax connector. If it cannot, set `imu.mount_yaw`, `imu.mount_pitch` and
  `imu.mount_roll`, see [configuration](configuration.md#imu).
- Keep it as far as you can from motors, steel, magnets and cables that carry power. They disturb
  the compass, and a few centimetres matter.
- The GNSS antenna needs a free view of the sky.
- Plug it into a USB port. The Linux kernel has the drivers (`xsens_mt` for the MTi-G-710's own
  cable, `ftdi_sio` for the Xsens converter), and the sensor appears as `/dev/ttyUSB0` or similar.
  The service user is in the group `dialout`, which may open it; nothing else needs installing.

The service finds the sensor by its USB numbers: 2639:any, or 0403:D388 to D38F. With another
converter, or with two sensors, set `imu.port`. It never opens the port of the dish, not even
if `imu.port` names it.

### What the service sets in it

It listens first and looks for the speed in use. Then it reads the model, firmware and filter
profile, and has the sensor send 10 samples a second, and position and satellites as often as
the sensor offers (1 to 4 Hz). This output configuration is the only thing it stores in the
sensor, and only if it differs. Other programs that use the sensor may have to set theirs again.

Entering the configuration restarts the sensor's filter; on an MTi-G-710 that took about 2.3 s.
Until the filter is valid, pitch and roll come from the accelerometer.

If nothing arrives for 2 s, the values are dropped and the link counts as silent; after 10 s the
port is opened again. A sensor that is plugged in later is found within a few seconds.

### Heading

`heading` in a sample is **magnetic**: where the x axis points, clockwise from magnetic north. It
is worked out from the magnetometer and the accelerometer, so it is right while the dish is at
rest and can swing during a move. The filter's own heading is only passed on as `filter_heading`,
for comparison. The reasons:

- The MTi-G-710's filter refers to magnetic north at first, but "calculates True North
  automatically when GNSS-position is available" [1]. When the change is complete it does not
  say, and the magnetic model named there is that of 2010-2015. In central Europe the
  declination now grows by about 0.13 deg a year, so an old model is off by a degree or so.
- Its default profile, *General*, does not use the magnetometer. It finds the heading by comparing
  GNSS and accelerometer, which takes movement [1]. A dish that stands still gives it nothing.

The profile that suits a dish is **GeneralMag** (number 3), which "bases its yaw mainly on
magnetic heading" [1]. *Automotive* takes the direction of travel for the heading and does not
suit at all. The service shows the active profile and does not change it, since `heading`
does not depend on it. To set it, use the maker's MT Manager. For the MTi-G only the number of
the profile is shown.

The valid flag of the filter also drops when GNSS has been missing for long [2], for example
indoors. The magnetic heading, pitch and roll are still usable then.

True heading = magnetic heading + declination. The declination comes from the World Magnetic Model
WMM2025 of NOAA and the British Geological Survey [3], for the position of the unit and today's
date. All 100 test values published with the model are met within their rounding. The model is
valid until the end of 2029; after that `vuqube/declination.py` needs new coefficients.
The model knows nothing of iron nearby, which can turn a compass by many degrees.

### Signs and units

| Value | Meaning |
|---|---|
| box axes | x forward, y left, z up, as printed on the sensor |
| `pitch` | deg, x axis above the horizon is positive (the sensor itself counts the other way) |
| `roll` | deg, right side down is positive |
| `acc` | m/s2; at rest about +9.8 on the axis that points up |
| `gyr` | deg/s about each axis, by the right-hand rule |
| `mag` | about 1 in total in an undisturbed field |
| `alt` | m above the WGS 84 ellipsoid, in central Europe some 45 m more than above the sea |

These are the axes of `sample` in the API. The IMU view and `vuqube imu` show the readings in the
axes of the dish instead, x where it looks, so that pitch and roll are those of the dish however
the sensor is mounted.

With `vuqube serve --sim`, a simulated sensor sits on the simulated dish.

## Finding the direction

With `orientation.source` on `auto`, the default, a sensor that sends values takes the place of
the site and the alignment entered by hand. Those are never changed by it, and count again when
there is no sensor or with `orientation.source` on `manual`.

| Quality | What it is | Good to about |
|---|---|---|
| live | the compass as it is now, with the disturbance by motors and steel. For placing the unit | 15 deg, more next to steel |
| calibrated | the result of an orientation run. Lock and tracking need it | 2 deg at best; the run says its own figure |
| refined | the same, corrected by a satellite that was locked | 1 deg |

### The orientation run

It starts when you press "Orientation run", or with `vuqube imu calibrate`. A lock or tracking
begins with one if there is none that is valid. Nothing else starts it: not a start of the
service, a new connection or the sensor. With `imu.auto_calibrate` off, only you start it, and
an alignment by hand is used meanwhile.

The dish turns through its whole azimuth range in 8 steps, so **keep the area around it clear**.
At each step it waits until it is still and takes the means of the readings. The run takes
control of the dish like a scan: STOP, a fault or a lost connection end it for good.

What is worked out:

- **Direction.** While the dish turns, the horizontal field of the earth, seen from the sensor,
  describes a circle. A disturbance that turns with the dish moves the centre of the circle and
  is thereby removed, and so is an oval distortion. Declination then gives true north.
- **Tilt of the base**, from the accelerometer over the azimuth. Every direction is then converted
  with it, so the unit need not stand level.
- **Elevation correction** (sensor on the reflector only), and whether the dish measures its
  elevation against gravity or against its base. This shows from about 0.7 deg of tilt; below
  that it does not matter. With the sensor elsewhere, `orientation.el_offset` is used, and
  gravity is assumed.

### The full calibration

"Full calibration", or `vuqube imu calibrate --full`, does the same at three elevations, 24
positions in about three minutes. It needs the sensor on the reflector. The dish knows its own
angles, so the field of the earth must turn exactly with them. What does not is a disturbance:

- **Compass.** The magnetism that goes with the reflector is found in all three axes and taken off
  every reading from then on, at any elevation.
- **Elevation.** The dish does not count its elevation quite evenly. The accelerometer shows by how
  much, and all pointing allows for it.

On the real dish, at 24 positions indoors, the error of the compass fell from 10.7 to 3.8 deg, and
at 5 positions that were not used for it to 3.3 deg. The dish showed 14 % more travel in elevation
than there was. What stands beside the unit, like a steel table, cannot be removed.

The calibration is kept in `orientation.json` in the data directory, and so is the last orientation
run. After a restart that run is taken over if tilt and compass still agree with it; otherwise it is
dropped. A turn of a few degrees meanwhile does not show, so start a run after moving the unit.
Calibrate again when the sensor or anything magnetic at the reflector was changed. The zero of the
gyroscope is measured whenever the dish is at rest.

If the readings do not fit a turning dish, the run fails and says so.

On the simulator, with a disturbance of a third of the horizontal field and 3 deg of tilt, the
dish pointed within 0.2 deg. That tests the calculation. It says nothing about real motors.

### What it cannot see

- **A disturbance that is fixed to the base**: a steel roof, the frame of the unit, a vehicle, a
  motor that does not turn along. It looks exactly like the field of the earth, however often
  the dish turns, and can be many degrees. The accuracy that is shown does **not** contain it.
- **A sensor mounted askew.** Each degree of yaw is a degree of azimuth. It is not in the figure
  either.
- With the sensor on the base (`imu.place` = `base`), the dish does not move for a run, and no
  disturbance of the compass can be removed at all.

Against all of these helps a **satellite**. After a TV lock the IMU view and `vuqube imu` offer
the better heading offset; "refine" (`vuqube imu refine`) takes it over until the next run.
Before you do, make sure that it is the right satellite: a lock knows it by its position only, and
if the orientation is several degrees off, it can be a neighbour. "Could also be" lists those.

### When the unit is moved

While the dish is at rest, any of these ends the validity of the run:

- the unit turns by more than 5 deg, felt by the gyroscope. What it shows at
  rest (1.9 deg/s in all on an MTi-G) is measured while gravity and compass stand still, and
  subtracted;
- it tilts by more than 1.5 deg;
- the compass changes by more than 12 deg for 3 s. This finds slow turns, but a car or a tool
  next to the sensor does the same.

A lock or tracking ends then and says so; start it again, and a new orientation run comes first.

With the sensor on the base, turn and tilt are also watched while the dish moves. Elsewhere
nothing is checked during a move and for 3 s after it. Afterwards, and when the sensor was silent
for a while, tilt and compass are compared with the run.

What still goes unnoticed:

- a slow turn (up to 1 deg/s) of less than 12 deg;
- a turn of less than 20 deg during a move of the dish or while the sensor was silent, or a tilt
  of less than 1.5 deg. With the sensor on the turntable or the reflector also **any** turn, if
  the elevation is more than 3 deg from that of the run, and a tilt along the beam; a tilt
  across it then shows from 3 deg;
- everything while the sensor is silent. The orientation says so.

The position is taken anew once the unit has been moved. Until there is a new 3D position, the
old one is used, with a remark. Without one for more than a minute, its age is shown.

## Placing the unit

The dish cannot look from 355 through 0 to 5 deg of its azimuth, by the coax connector, nor
outside narrower limits. The Placing view, or `vuqube place 19.2` for one satellite, shows where
this dead zone lies and how far to turn the unit so that it is opposite the satellite, or
opposite the middle of the arc without one.

1. Put the unit where it has a free view, and wait for a 3D position.
2. Turn it as shown. **Clockwise is seen from above.** The compass cannot be relied on while the
   unit is turned: hold it still for a second ("settling" goes off).
3. Level it. With the sensor on the reflector, only the tilt across the beam is known before an
   orientation run.
4. Start a lock or tracking, or an orientation run.

The value is only good to about 15 deg before an orientation run. That suffices, since the dead
zone is 10 deg wide and is put as far away as possible.

## When it refuses

| Message | What to do |
|---|---|
| no 3D position yet | free view of the sky for the antenna; or enter `site.latitude` and `site.longitude` |
| was not found, or is silent | check the cable, unplug it and plug it in again; see `imu.port` |
| almost no horizontal field | mount the sensor further from magnets, motors and steel |
| readings do not fit a turning dish | leave the unit alone during the run, keep tools and cars away |
| the unit was moved | start again |

### Sources

1. Xsens, *MTi User Manual*, MT0605P 2020.A, 4.3.4 (filter profiles) and 5.2.3 (true and magnetic
   north): <https://www.farnell.com/datasheets/3045835.pdf>
2. Xsens, *MT Low Level Communication Protocol*, MT0101P 2020.A, tables 25 to 30:
   <https://www.xsens.com/hubfs/Downloads/Manuals/MT_Low-Level_Documentation.pdf>
3. NOAA/NCEI, World Magnetic Model: <https://www.ncei.noaa.gov/products/world-magnetic-model>

The restart time of the filter and the numbers of firmware 1.10 were measured with an
MTi-G-710. The reader itself has so far run only against a scripted sensor, not a real one.
