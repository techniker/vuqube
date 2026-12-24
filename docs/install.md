# Installation

For a Raspberry Pi with Raspbian 13 or later, Python 3.13 and the dish on USB.

## Install or update

Copy the repository to the Pi, then in that copy:

    sudo deploy/install.sh

The script

- installs `python3-aiohttp`, `python3-paho-mqtt`, `python3-serial`, `python3-sgp4` and
  `ca-certificates`,
- creates the system user `vuqube`, a member of `dialout` for access to the port,
- puts the program into `/opt/vuqube` and the command into `/usr/local/bin/vuqube`,
- creates `/var/lib/vuqube` for the configuration, scans and NVRAM backups,
- starts the service `vuqube` now and at every boot. The first start makes a random
  access token.

Run it again to update. The configuration, the token and the data are kept. The
service restarts: a dish that is moving is stopped, and a scan is interrupted.

The web console is then at `http://<address of the Pi>:8080`. It asks for the access
token, which this command shows on the Pi:

    sudo vuqube token

The connection is not encrypted. Use it in a trusted network or over a VPN, and do not
make the port reachable from the internet.

## The command line, also from another machine

The command needs the token in the environment variable `VUQUBE_TOKEN`, or in a file:

    mkdir -p ~/.config/vuqube
    (umask 077; cat > ~/.config/vuqube/token)      # paste the token, Enter, Ctrl-D

From another machine with Python 3.13, name the service with `--url` or `VUQUBE_URL`:

    export VUQUBE_URL=http://<address of the Pi>:8080
    python3 -m vuqube.cli status                   # in a copy of the repository

| Command | |
|---|---|
| `vuqube status` | state, position, signal, faults |
| `vuqube goto --az 120 --el 30` | move to dish angles; either can be left out |
| `vuqube nudge cw` | also `ccw`, `up`, `down`: one small, inexact step |
| `vuqube stop` | stop all motion and any scan |
| `vuqube lnb 18 --tone` | LNB supply: 0, 13, 14 or 18 V |
| `vuqube tune 1200 27500 2 0` | MHz, kbit/s, standard, polarity |
| `vuqube scan start --az 60 180 --el 20 40` | scan a region, after showing how long it takes; without a region, the full reachable sky |
| `vuqube scan status`, `list` | the current scan, all scans |
| `vuqube scan pause`, `cancel` | the current scan |
| `vuqube scan resume ID`, `delete ID` | a stored scan |
| `vuqube scan export ID -o FILE` | the points as CSV |
| `vuqube satscan plan`, `start` | the satellites and the region to scan, and the scan itself |
| `vuqube satscan show ID` | the peaks found |
| `vuqube satscan align ID PEAK LONGITUDE` | the alignment if that peak is the satellite at that longitude, east positive; only `--save` puts it to use |
| `vuqube tv list`, `lock LONGITUDE`, `status`, `cancel` | find a TV satellite and stay on it |
| `vuqube track search TEXT`, `passes ID` | find a satellite and its passes, see [tracking.md](tracking.md) |
| `vuqube track start ID`, `status`, `stop` | follow it through its next pass |
| `vuqube config [KEY]` | show all values or one |
| `vuqube config set KEY=VALUE ...` | change one or more together; `KEY=-` asks for the value |
| `vuqube raw nvramread` | a line for the console of the dish |
| `vuqube unlock`, `vuqube lock` | allow service commands for a while, or end that |
| `vuqube ack` | acknowledge a fault |
| `vuqube emergency-off` | cut the power, if a switch is configured |
| `sudo vuqube token` | show the access token, only on the Pi itself |

`--watch` with `scan start`, `status`, `resume` and `satscan start` shows percent and
remaining time until the scan ends. Ctrl-C ends only the watching. If the scan is paused
or cancelled meanwhile, the exit code is 1.

`--json` prints the answer as JSON. Exit codes: 0 done, 1 refused, 2 the service or
the dish cannot be reached.

## Satellite data

Tracking needs HTTPS access to `celestrak.org` and a clock that is right: check it with
`timedatectl`. Everything else works without the internet.

## Token

To change it: `vuqube config set access.token=-`, then type the new one, at least 16
characters. Everybody has to log in again.

If the configuration file cannot be read, the service makes a token that is valid until
its next start. `sudo vuqube token` shows that one too.

## MQTT password

To change the address, port or TLS setting of the broker while a password is stored, the
password has to be given again, so that it cannot be sent to a stranger:

    vuqube config set mqtt.enabled=true mqtt.host=broker.example mqtt.password=-

This asks for the password. In scripts, it is read from the standard input. Secrets are
not accepted on the command line itself, where they would stay in the shell history.

## Look after it

    systemctl status vuqube
    journalctl -u vuqube
    sudo systemctl restart vuqube

Changes of `serial.*`, `access.host` and `access.port` take effect after a restart.
A configuration file with mistakes does not keep the service from starting: `vuqube
status` shows what was replaced by defaults, and a copy is kept as `config.json.broken`.

To move to another Pi, install there, stop the service, copy the contents of
`/var/lib/vuqube` with owner `vuqube`, and start it.

## Try it without a dish

In a copy of the repository, with these Python packages installed:

    python3 -m vuqube.cli serve --sim

The simulated dish has a configuration of its own in `~/.local/state/vuqube-sim`. The
first start makes a token; `python3 -m vuqube.cli token --sim` shows it.

## Remove

    sudo systemctl disable --now vuqube
    sudo rm -r /etc/systemd/system/vuqube.service /usr/local/bin/vuqube /opt/vuqube
    sudo systemctl daemon-reload
    sudo userdel vuqube
    sudo rm -r /var/lib/vuqube       # configuration, scans and NVRAM backups
