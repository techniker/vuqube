# How it is built

## Structure

    browser ---HTTP, WebSocket--+
    command line ---HTTP--------+--> controller --> driver --> transport --> USB --> dish
    MQTT broker ----------------+        ^                         \--> simulator
                                         |
        sky scans, satellite lock, tracking (one at a time, with a lease)

One Python process with one event loop, on a Pi Zero. Drawing happens in the browser. What takes
long, such as writing files, finding peaks, downloads and passes, runs in threads.

| Module | Task |
|---|---|
| `transport.py` | the USB port: sends character by character and waits for each echo, finds the end of a reply, reconnects |
| `protocol.py` | parsers for replies, conversion between counts and degrees |
| `driver.py` | typed operations, plausibility of readings, the interfaces for other hardware |
| `gate.py` | one command at a time; a stop overtakes everything that waits |
| `controller.py` | the only path to the dish: limits, who has control, faults, telemetry, snapshot |
| `motion.py`, `stopping.py` | follow an axis until it has arrived or stalled; hold it and judge the result |
| `lease.py` | exclusive control for scans, lock and tracking; ends with STOP, a fault or a lost link |
| `service.py` | the raw console and the unlock |
| `scan.py`, `scan_api.py` | sky scans and their routes |
| `satscan.py`, `satellites.json` | satellite arc, peaks, alignment, list of satellites |
| `lnb.py`, `satlock.py`, `lock_api.py` | LNB and receiver settings for a satellite, the lock, its routes |
| `imu.py`, `imu_sim.py`, `declination.py` | the motion sensor: port, protocol, latest values; a simulated one; magnetic declination |
| `orientation.py` | the one source of site and alignment: from the sensor or by hand. Orientation run, base moved, tilt |
| `imu_api.py` | placing help, 3D scene, routes of the sensor |
| `catalog.py`, `tracking.py`, `track_api.py` | CelesTrak data with its cache, positions and passes, following, routes |
| `api.py`, `web/` | HTTP, WebSocket and the web console: plain HTML, CSS and JavaScript, nothing to build |
| `mqtt.py`, `power.py` | MQTT client, power switch |
| `config.py` | all settings in one schema; the Config view is generated from it |
| `cli.py` | assembles the service, and the command line |
| `simulator.py` | a simulated dish console, made from recordings of the real one |

## Principles

- **One path.** Whatever moves the dish goes through the controller, which checks the limits. This
  includes the raw console.
- **Measurements decide.** A stop reads where the axis is and tells it to stay there. The model of
  the motion only decides whether a second reading is needed.
- **Nothing starts by itself.** A start or a reconnection only reads, and the motion sensor never
  moves the dish. Scans, locks and tracking need a new request after an interruption. An
  orientation run is part of the lock or tracking that was asked for, or a request of its own.
- **Say what is not known.** Values carry their age and whether they can be read. `unstopped`
  names each axis that may still be driven, until a reading or a completed move shows otherwise.
- **The dish sets the pace.** It keeps only the first character of a USB packet, elevation needs
  silence before it is read, and constant polling pulls it down. See [protocol](dish/protocol.md)
  and [position and motion](dish/limits.md).

## Data directory

`/var/lib/vuqube`, readable by the service only:

| | |
|---|---|
| `config.json` | settings and token |
| `scans/<id>/meta.json`, `points.csv` | a scan: `row,ts,az,el,rf`, in dish angles |
| `nvram-<time>.txt` | copies of the NVRAM, made at each service unlock |
| `celestrak/` | stored orbital data |
| `satellites.json` | optional: your own list of satellites |

## Measured on the Pi Zero

| | |
|---|---|
| Start of the service | about 10 s |
| Memory | 30 MB |
| CPU at rest, one reading per second | about 10 % |
| CPU during a fast sweep, reading without a pause | 85 % |
| One azimuth and RF reading | 39 ms |
| Passes of a low satellite for 24 hours | 1.2 s |

## Extending it

The interfaces in `driver.py` are the places for new hardware.

- **Another motion sensor**: a class with the interface of `Imu` in `imu.py`: `sample`, `gnss`,
  `info`, `start`, `close`, `configure`, `subscribe`. It needs accelerometer and magnetometer;
  `orientation.py` does the rest. `AttitudeSensor` in `driver.py` is not used.
- **SDR**: `SignalSource` returns the level a scan records, so an SDR can take the place of the
  level detector of the dish without changes to the scan. `Receiver` is the interface for tuning.
  The LNB stays powered by the dish, so the SDR needs a splitter that blocks DC towards it. A Pi
  Zero is too slow for this.
- **Another Pi**: install there and copy the data directory, see [installation](install.md).

## Development

    python3.13 -m venv .venv
    .venv/bin/python -m pip install -e '.[dev]'
    .venv/bin/python -m pytest -q -W error -n 4
    .venv/bin/python -m vuqube.cli serve --sim

About 800 tests run on the simulator in under a minute. The simulated clock runs up to 40 times
faster, so on a busy computer a test can fail for its timing alone: repeat it by itself.

`tools/probe.py` talks to the dish without the service, for exploring. Stop the service first.
Never send `nvramwrite`, `iw`, `cal`, `reset` or `spitest`: they can lose the factory calibration.
