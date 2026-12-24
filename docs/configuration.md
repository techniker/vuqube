# Configuration

Change settings in the web console under Config, or with `vuqube config set KEY=VALUE`. Both
check the values first; if one is wrong, nothing is saved. Changes apply at once, except where
"restart" is noted. No setting moves the dish. Narrowing a limit while an axis is on its way
beyond it holds that axis.

The file is `/var/lib/vuqube/config.json`, readable by the service only. Missing keys have
their default. A file with mistakes is repaired with defaults and kept as `config.json.broken`.

## Dish and motion

| Key | Default | Range | Meaning |
|---|---|---|---|
| `serial.port` | `/dev/ttyACM0` | | port of the dish; it is then followed by its USB name, whatever its number. Restart |
| `serial.reconnect_s` | 2 s | 0.5-60 | how often a lost dish is looked for. Restart |
| `limits.az_min`, `limits.az_max` | 5, 355 deg | 5-355 | azimuth limits in dish angles |
| `limits.el_min`, `limits.el_max` | 17, 44 deg | 17-44 | elevation limits; the dish itself stops at about 14.7 and 45 |
| `motion.tolerance_deg` | 0.8 deg | 0.8-5 | how close to the target counts as arrived |
| `motion.timeout_s` | 45 s | 5-300 | after this a move is held and reported as a fault |
| `telemetry.moving_hz` | 5 Hz | 1-5 | how often azimuth is read during a move |
| `telemetry.idle_hz` | 1 Hz | 0.1-5 | how often values are read at rest; less saves CPU time |

The limits can be narrowed, for example around an obstacle, but not widened: the ranges are what
was confirmed on this dish, see [position and motion](dish/limits.md).

## Place and direction

| Key | Default | Range | Meaning |
|---|---|---|---|
| `site.name` | empty | | your name for the place |
| `site.latitude` | none | -90 to 90 | degrees, north positive |
| `site.longitude` | none | -180 to 180 | degrees, east positive |
| `orientation.heading_offset` | 0 deg | -360 to 360 | compass direction of the dish's zero, the coax connector |
| `orientation.el_offset` | 0 deg | -20 to 20 | dish elevation minus true elevation |
| `orientation.aligned` | false | | whether the two offsets are right. Lock and tracking need it, or a motion sensor |
| `orientation.source` | `auto` | `auto`, `manual` | `auto`: position and direction come from the motion sensor if it works, else from the values above. `manual`: always the values above |

Compass azimuth = (heading offset + dish azimuth) mod 360. Two ways to find the offset:
[operation](operation.md#which-way-the-dish-faces). If the dish has been moved, set
`orientation.aligned` to false until the offsets are right again.

## IMU

An Xsens MTi-G-710 or MTi-G on the dish. See [IMU](imu.md).

| Key | Default | Range | Meaning |
|---|---|---|---|
| `imu.enabled` | true | | look for the sensor and use it; harmless without one |
| `imu.port` | empty | | its serial port; empty means it is found by its USB name |
| `imu.place` | `reflector` | `reflector`, `turntable`, `base` | the part it is fixed to: tilts with the dish, only turns with it, or stands still |
| `imu.mount_yaw` | 0 deg | -360 to 360 | its x axis is turned this far clockwise, seen from above, from where the dish looks; on the base, from the direction of the coax connector |
| `imu.mount_pitch` | 0 deg | -180 to 180 | its x axis points this far above the boresight; on the turntable or the base, above the level |
| `imu.mount_roll` | 0 deg | -180 to 180 | its right side is this far down |
| `imu.auto_calibrate` | true | | a lock or tracking begins with an [orientation run](imu.md#the-orientation-run) if there is no valid one |

The three angles turn the sensor in this order: yaw, then pitch, then roll. A changed port is
used within a few seconds.

## LNB

| Key | Default | Options | Meaning |
|---|---|---|---|
| `lnb.type` | `universal` | `universal`, `us_circular` | the LNB that is fitted; a lock works out voltage, tone and frequency from it |

The voltage and the tone themselves are set in the Receiver view or with `vuqube lnb`.

## Scans

| Key | Default | Range | Meaning |
|---|---|---|---|
| `scan.mode` | `fast` | `fast`, `precise` | read while sweeping, or stop at every point |
| `scan.el_step` | 1 deg | 1-10 | distance of the rows |
| `scan.az_step` | 1 deg | 1-20 | distance of the points, precise mode only |
| `scan.settle_s` | 0.5 s | 0-10 | pause at each point, precise mode only |
| `scan.samples` | 3 | 1-100 | readings per point, precise mode only |
| `satscan.band_deg` | 4 deg | 0.5-20 | scanned on each side of the satellite arc |
| `satscan.min_snr` | 5 | 1-100 | how far a peak must stand out from the noise |
| `satscan.beam_deg` | 3 deg | 0.5-10 | satellites closer together than this cannot be told apart |

The first five are defaults that can be changed for each scan.

## Access

| Key | Default | Range | Meaning |
|---|---|---|---|
| `access.token` | made at the first start | 16 characters or more | signs in to the web page and the API. Secret |
| `access.host` | `0.0.0.0` | | address to listen on; `127.0.0.1` allows this machine only. Restart |
| `access.port` | 8080 | 1-65535 | restart |
| `access.unlock_s` | 300 s | 10-3600 | how long the service unlock lasts at most |

## MQTT

| Key | Default | Meaning |
|---|---|---|
| `mqtt.enabled` | false | needs a host |
| `mqtt.host`, `mqtt.port` | empty, 1883 | the broker |
| `mqtt.username`, `mqtt.password` | empty | the password is secret; give it again when host, port or TLS change |
| `mqtt.tls` | false | encrypt the connection to the broker |
| `mqtt.prefix` | `vuqube` | start of all topics |

Who may publish to the command topics can move the dish: see [MQTT](mqtt.md#security).

## Power switch

For "Emergency off". Test it once before you rely on it.

| Key | Default | Meaning |
|---|---|---|
| `power.method` | `none` | `http` or `mqtt` |
| `power.off_url` | empty | for `http`: gets a POST and must answer with a 2xx status. Secret, as it can hold credentials |
| `power.off_topic`, `power.off_payload` | empty, `OFF` | for `mqtt`: the topic, without the prefix, and the message |

Emergency off counts as done when the switch or the broker has confirmed the request. Whether the
power is really off, the service cannot see. There is no "on": switch the dish on again yourself.

## Display

| Key | Default | Options |
|---|---|---|
| `display.frame` | `dish` | `dish`, `compass`: the azimuth shown first |
| `display.colormap` | `viridis` | `viridis`, `inferno`, `magma`, `plasma`, `gray` |
