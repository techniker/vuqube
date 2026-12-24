# Image for a balenaFin

A ready-to-flash system for a balenaFin with a Compute Module 3 or 3+, for use without a display
inside the enclosure of the dish: Raspberry Pi OS Lite (Debian 13, 64 bit) with this program.

| | |
|---|---|
| Login | `ssh USER@vuqube.local` with the user and password given to the build; `sudo` asks for the same password |
| Network | Ethernet, address by DHCP; it keeps trying until a cable and a router are there |
| Program | starts at every boot and reconnects to the dish by itself |
| Web console | `http://vuqube.local:8080`, with the token from `sudo vuqube token` |
| Made at the first start | access token and SSH host keys, so every unit has its own; the system grows to the size of the eMMC |

## Build

Needs Docker, about 6 GB of free space and the internet. It takes the latest Raspberry Pi OS.

    deploy/image/build.sh USER PASSWORD [HOSTNAME]

The result is `dist/vuqube-balenafin.img.xz`. The user name must be in lower case;
the host name is `vuqube` if none is given. There is no default password.

## Flash

1. Take the balenaFin off its power supply: neither the Phoenix connector nor the barrel jack may
   be connected.
2. Connect its micro-USB port **PRG** (DBG on v1.0) to the computer. On v1.1 it then enters
   flashing mode; v1.0 does so when it is powered on with this cable connected.
3. In balenaEtcher choose the image and the eMMC of the balenaFin, and flash. **Check the size of
   the drive**: everything on it is erased.
4. Unplug the micro-USB cable. With it, the board does not start normally.
5. Connect Ethernet, the USB cable of the dish and the power supply, 6 to 30 V. The first start
   takes longer than later ones.

If `vuqube.local` is not found, look up the address of `vuqube` in the router.

## Before it goes into the enclosure

- Try everything on the table first: login, web console, the dish on USB, and a power cut.
- **Use a strong password**, or change it with `passwd`, if others can reach the network: this login
  can move the dish.
- Do not shut it down from afar with `poweroff`: the board then switches its supply off and
  starts again only after its power was interrupted. `sudo reboot` is meant for a restart.
- Leave the cables slack for the full turn and tilt if the board moves with the dish, and keep it away
  from a [motion sensor](imu.md): its currents and metal disturb the compass.
- The board is rated for -25 to 70 deg C. A closed enclosure in the sun can come close to that:
  `vcgencmd measure_temp` shows the temperature of the processor.

Settings, token and scans of another Pi can be taken along, see [installation](install.md).
