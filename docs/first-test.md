# First test with the motion sensor

About half an hour, outdoors with a free view to the south. Keep the plug of the dish within
reach: STOP is not safety-rated.

## 1. Connect

1. Fix the sensor firmly, see [fitting](imu.md#fitting-and-connecting). Leave the cable enough
   slack for the full turn and the tilt.
2. Under Config, Motion sensor, set where it is fixed: reflector, turntable or base.
3. Plug it in. The IMU view shows the link as up within about a minute.

## 2. Check the signs, dish at rest

| Do this | Expect in the IMU view |
|---|---|
| nothing | total acceleration about 9.8 m/s2 |
| compare with a phone compass, held away from the dish | heading within 15 deg of where the dish looks |
| move the elevation from 20 to 40 (sensor on the reflector) | boresight elevation rises by about 20 deg |
| move the azimuth by +90 (sensor on reflector or turntable) | heading rises by about 90 deg: the dish counts clockwise |

If one is wrong, stop here. The sensor is mounted differently from the settings: correct
`imu.place` or the `imu.mount_*` values.

## 3. Place the unit

1. Wait for a 3D position in the IMU view.
2. Open Placing on a phone and follow it. Turn the unit, then hold it still for a second.
3. Level it roughly.

## 4. Orientation run

1. Clear the area. Press "Orientation run" with a finger ready for STOP; the dish turns through
   its whole range.
2. Note the accuracy it reports. Run it twice: the heading offsets should agree within 2 deg.
3. During a third run press STOP. The dish must hold, and the run must not go on.

## 5. Point

1. Satellites, TV satellites: choose Astra 1 and press "Scan and lock".
2. If a receiver is connected, check that it really is Astra 1. Only then use the offered
   heading offset.
3. Track a satellite from the visible list and watch the 3D and Boresight views.

## 6. Move the unit on purpose

Turn it by about 20 deg with the dish at rest. The console must say that the unit was moved, and
a lock must end.

## To write down

For tuning: accuracy of the run, difference between two runs, offset suggested by the satellite,
whether "the unit was moved" appeared without reason, and any elevation move that ended about
1 deg low.
