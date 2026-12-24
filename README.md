# VuQube remote control

Control a MaxView VuQube satellite dish through its USB service console: from a web page, the
command line, HTTP or MQTT. One Python service runs on a Raspberry Pi next to the dish; a Pi Zero
is enough.

![The Operate view: azimuth, elevation, RF level and controls](docs/images/operate.png)

## Features

- **Pointing** by angle, in dish or compass direction, with limits and a STOP that is always in reach
- **Live display** of azimuth, elevation, RF level, LNB supply, receiver, faults and events
- **Sky scans** as a heatmap, of a region or everything within reach; pause, resume, export as PNG or CSV
- **TV satellites**: choose one from a list, scan for it and stay on it
- **Tracking** of any satellite in the CelesTrak catalogue, with its next passes
- **Motion sensor** (optional, Xsens MTi-G or MTi-G-710): finds the direction of the dish, calibrates
  its own compass and helps to place the unit
- **3D view** of the dish, the sky above it and the view along the boresight
- **Simulator** of the dish and the sensor, for trying it out and for the tests

| Sky scan | 3D view |
|---|---|
| ![Heatmap of a scan along the satellite arc](docs/images/scan.png) | ![The dish under the sky with the satellite arc](docs/images/scene.png) |

All pictures show the simulated dish.

## Try it without a dish

Needs Python 3.13. In a copy of this repository:

```sh
python3.13 -m venv .venv
.venv/bin/pip install .
.venv/bin/vuqube serve --sim
```

In a second terminal, `.venv/bin/vuqube token --sim` shows the access token. Open
<http://localhost:8080> and sign in with it.

## Install on a Raspberry Pi

You need Raspbian 13 or later and the dish on a USB port. In a copy of this repository on the Pi:

```sh
sudo deploy/install.sh
sudo vuqube token
```

Open `http://<address of the Pi>:8080` and sign in with the token. The service starts at every boot
and reconnects to the dish by itself. Run the installer again to update. More in
[Installation](docs/install.md).

## Safety

- **STOP is not safety-rated.** The only sure way to stop the dish is to cut its power. Set up a
  switchable socket before you run it with nobody nearby.
- STOP, also on the Escape key, holds the dish where it is. It coasts about 4 degrees in azimuth.
- Nothing moves by itself after a start, a restart or a reconnection.
- The connection is not encrypted. Use it in a trusted network or over a VPN, never open to the
  internet.

## Status

| Part | State |
|---|---|
| Pointing, STOP, live display, sky scans | used on a real dish |
| Motion sensor (MTi-G), orientation run, full calibration | used on a real dish, indoors; not yet checked against a satellite |
| Tracking | follows the calculated path on a real dish; reception not yet confirmed |
| Alignment by satellites, satellite scans, TV lock | work on the simulator; not yet confirmed with a real satellite signal |
| Built-in receiver | accepts tuning commands but has never reported reception |
| MQTT | tested with Mosquitto, without TLS and login |
| SDR as receiver | planned; the [interface for it](docs/architecture.md#extending-it) is there |

Developed on one unit with firmware `perosa.h 648`. Others may behave differently: compare with the
[notes on the dish](docs/dish/hardware.md) first.

## Documentation

| Using it | |
|---|---|
| [Installation](docs/install.md) | install, update, command line, token, remove |
| [Image for a balenaFin](docs/image.md) | ready-to-flash system for use inside the enclosure |
| [Operation](docs/operation.md) | the web console, view by view |
| [Configuration](docs/configuration.md) | every setting |
| [Satellite scans](docs/satellites.md) | alignment, peaks, TV satellites |
| [Tracking](docs/tracking.md) | passes, limits, orbital data |
| [Motion sensor](docs/imu.md), [first test](docs/first-test.md) | mounting, finding the direction, checklist |
| [Troubleshooting](docs/troubleshooting.md) | when something does not work |

| Building on it | |
|---|---|
| [HTTP API](docs/api.md), [MQTT](docs/mqtt.md) | for other programs |
| [Architecture](docs/architecture.md) | structure, principles, development, extensions |

| The dish itself | |
|---|---|
| [Hardware](docs/dish/hardware.md) | parts, LNB, signal levels |
| [Console protocol](docs/dish/protocol.md), [commands](docs/dish/commands.md) | what the USB console understands |
| [Position and motion](docs/dish/limits.md), [NVRAM](docs/dish/nvram.md) | travel, accuracy, stored values |

The raw recordings behind these notes are in [`docs/dish/captures`](docs/dish/captures).

## Development

```sh
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q -n 4
```

The tests need no hardware. A few depend on timing and can fail on a busy computer; repeat those by
themselves.

## Credits

[saveitforparts](https://github.com/saveitforparts/Tailgater-Microwave-Imaging) and
[GooseThings](https://github.com/GooseThings/ExrtaTailgaterrestrial) published the notes on a related
dish that this project started from. Orbital data comes from [CelesTrak](https://celestrak.org), the
magnetic model from [NOAA/NCEI](https://www.ncei.noaa.gov/products/world-magnetic-model).

This is an independent project, not connected with Maxview or Xsens.

## License

[MIT](LICENSE)
