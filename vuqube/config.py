"""The configuration: one schema, validated, stored as a JSON file.

Keys are flat dotted strings such as "limits.el_max"; the file nests them as
objects. A Config never changes: `update` returns a new one. Messages about
rejected values never quote them, since they may be secrets.
"""
import contextlib
import json
import math
import os
import tempfile

SCHEMA = {}


def _key(key, type_, default, label, *, min=None, max=None, unit="",
         options=None, secret=False, nullable=False):
    """Add a schema entry.

    For strings, `min` is the minimum length; an empty string is still accepted
    where it is the default.
    """
    SCHEMA[key] = {
        "type": type_, "default": default, "min": min, "max": max,
        "unit": unit, "label": label, "group": key.split(".")[0],
        "secret": secret, "options": options, "nullable": nullable,
    }


_key("serial.port", "str", "/dev/ttyACM0", "Serial port", min=1)
_key("serial.reconnect_s", "float", 2, "Reconnect interval", min=0.5, max=60, unit="s")

# The bounds are the measured travel with margin, so limits can only be narrowed.
_key("limits.az_min", "float", 5, "Azimuth minimum", min=5, max=355, unit="deg")
_key("limits.az_max", "float", 355, "Azimuth maximum", min=5, max=355, unit="deg")
_key("limits.el_min", "float", 17, "Elevation minimum", min=17, max=44, unit="deg")
_key("limits.el_max", "float", 44, "Elevation maximum", min=17, max=44, unit="deg")

# The dish lands within 0.4 deg in azimuth and 0.6 deg in elevation.
_key("motion.tolerance_deg", "float", 0.8, "Arrival tolerance", min=0.8, max=5, unit="deg")
_key("motion.timeout_s", "float", 45, "Move timeout", min=5, max=300, unit="s")

# Elevation needs 0.2 s of silence before a reading, hence at most 5 Hz.
_key("telemetry.moving_hz", "float", 5, "Rate while moving", min=1, max=5, unit="Hz")
_key("telemetry.idle_hz", "float", 1, "Rate at rest", min=0.1, max=5, unit="Hz")

_key("site.name", "str", "", "Site name")
_key("site.latitude", "float", None, "Latitude", min=-90, max=90, unit="deg",
     nullable=True)
_key("site.longitude", "float", None, "Longitude", min=-180, max=180, unit="deg",
     nullable=True)

_key("orientation.heading_offset", "float", 0, "Heading offset", min=-360, max=360,
     unit="deg")
_key("orientation.el_offset", "float", 0, "Elevation correction", min=-20, max=20,
     unit="deg")
_key("orientation.aligned", "bool", False, "Aligned")
_key("orientation.source", "str", "auto", "Direction comes from", options=["auto", "manual"])

# The sensor on the dish; see docs/imu.md.
_key("imu.enabled", "bool", True, "Use the IMU")
_key("imu.port", "str", "", "IMU serial port")
_key("imu.place", "str", "reflector", "Where the IMU sits",
     options=["reflector", "turntable", "base"])
_key("imu.mount_yaw", "float", 0, "IMU mounting, yaw", min=-360, max=360, unit="deg")
_key("imu.mount_pitch", "float", 0, "IMU mounting, pitch", min=-180, max=180, unit="deg")
_key("imu.mount_roll", "float", 0, "IMU mounting, roll", min=-180, max=180, unit="deg")
_key("imu.auto_calibrate", "bool", True, "Orientation run before lock and tracking")

_key("scan.mode", "str", "fast", "Scan mode", options=["fast", "precise"])
_key("scan.el_step", "int", 1, "Elevation step", min=1, max=10, unit="deg")
_key("scan.az_step", "int", 1, "Azimuth step", min=1, max=20, unit="deg")
_key("scan.settle_s", "float", 0.5, "Settle time", min=0, max=10, unit="s")
_key("scan.samples", "int", 3, "Samples per point", min=1, max=100)

_key("satscan.band_deg", "float", 4, "Band around the arc", min=0.5, max=20, unit="deg")
_key("satscan.min_snr", "float", 5, "Minimum signal to noise", min=1, max=100)
_key("satscan.beam_deg", "float", 3, "Beam width", min=0.5, max=10, unit="deg")

# What the satellite lock takes to be fitted. Setting it switches nothing.
_key("lnb.type", "str", "universal", "LNB type", options=["universal", "us_circular"])

_key("mqtt.enabled", "bool", False, "MQTT enabled")
_key("mqtt.host", "str", "", "Broker host")
_key("mqtt.port", "int", 1883, "Broker port", min=1, max=65535)
_key("mqtt.username", "str", "", "User name")
_key("mqtt.password", "str", "", "Password", secret=True)
_key("mqtt.tls", "bool", False, "Use TLS")
_key("mqtt.prefix", "str", "vuqube", "Topic prefix", min=1)

_key("access.token", "str", "", "Access token", min=16, secret=True)
_key("access.host", "str", "0.0.0.0", "Listen address", min=1)
_key("access.port", "int", 8080, "Listen port", min=1, max=65535)
_key("access.unlock_s", "int", 300, "Service unlock time", min=10, max=3600, unit="s")

_key("power.method", "str", "none", "Power switch", options=["none", "http", "mqtt"])
# Such URLs often carry credentials.
_key("power.off_url", "str", "", "Power off URL", secret=True)
_key("power.off_topic", "str", "", "Power off topic")
_key("power.off_payload", "str", "OFF", "Power off payload")

_key("display.frame", "str", "dish", "Azimuth frame", options=["dish", "compass"])
_key("display.colormap", "str", "viridis", "Heatmap colours",
     options=["viridis", "inferno", "magma", "plasma", "gray"])

_TYPES = {"int": (int,), "float": (int, float), "bool": (bool,), "str": (str,)}


# A rejected value in a file switches off what relies on it, so that the default
# that replaces it cannot take effect, such as MQTT without its TLS setting.
_SWITCHED_OFF_BY = (
    ("mqtt.", "mqtt.enabled"),
    ("power.", "power.method"),
    ("orientation.heading_offset.", "orientation.aligned"),
    ("orientation.el_offset.", "orientation.aligned"),
)


class ConfigError(Exception):
    """Rejected values; `errors` maps each key to a message."""

    def __init__(self, errors):
        super().__init__("; ".join(f"{key}: {text}" for key, text in errors.items()))
        self.errors = errors


def _check(spec, value):
    """Why `value` does not fit `spec`, or None if it does."""
    if value is None:
        return None if spec["nullable"] else "a value is required"
    kind = spec["type"]
    # bool is a subclass of int, so it needs its own test.
    if not isinstance(value, _TYPES[kind]) or isinstance(value, bool) != (kind == "bool"):
        return f"must be of type {kind}"
    if isinstance(value, float) and not math.isfinite(value):
        return "must be a finite number"
    if spec["options"] is not None and value not in spec["options"]:
        return "must be one of " + ", ".join(map(str, spec["options"]))
    if kind == "str":
        if spec["min"] and len(value) < spec["min"] and value != spec["default"]:
            if spec["min"] == 1:
                return "must not be empty"
            return f"must have at least {spec['min']} characters"
    elif kind != "bool":
        if spec["min"] is not None and value < spec["min"]:
            return f"must be at least {spec['min']}"
        if spec["max"] is not None and value > spec["max"]:
            return f"must be at most {spec['max']}"
    return None


def _validate(key, value):
    """Why `value` cannot be stored under `key`, or None if it can."""
    if key not in SCHEMA:
        return "unknown key"
    message = _check(SCHEMA[key], value)
    if not message and key == "mqtt.prefix" and ("+" in value or "#" in value):
        return "must not contain the wildcards + or #"
    return message


def _convert(key, value):
    return float(value) if SCHEMA[key]["type"] == "float" and value is not None else value


def _broken_rules(values):
    """The rules spanning two keys that `values` breaks.

    Each as (key, message, other key, message): the first pair is reported if
    that key was changed, else the second.
    """
    for axis in ("az", "el"):
        low, high = f"limits.{axis}_min", f"limits.{axis}_max"
        if not values[low] < values[high]:
            yield (high, f"must be above the minimum of {values[low]:g}",
                   low, f"must be below the maximum of {values[high]:g}")
    if values["mqtt.enabled"] and not values["mqtt.host"]:
        yield ("mqtt.host", "is required while MQTT is enabled",
               "mqtt.enabled", "needs a broker host")
    for method, target, name in (("http", "power.off_url", "URL"),
                                 ("mqtt", "power.off_topic", "topic")):
        if values["power.method"] == method and not values[target]:
            yield (target, f"is required by the {method} power switch",
                   "power.method", f"{method} needs a power off {name}")


def _flatten(tree):
    """Nested JSON objects to dotted keys, and the keys that were given twice."""
    flat, twice = {}, set()

    def walk(branch, prefix):
        for name, value in branch.items():
            key = prefix + name
            if key not in SCHEMA and isinstance(value, dict) and any(
                    known.startswith(key + ".") for known in SCHEMA):
                walk(value, key + ".")
                continue
            if key in flat:
                twice.add(key)
            flat[key] = value

    walk(tree, "")
    return flat, twice


def _keep_copy(path, data):
    """Keep `data` in a private `*.broken` file next to `path`; return its name."""
    path = os.fspath(path)
    directory, base = os.path.split(path)
    for name in os.listdir(directory or "."):
        if name.startswith(base + ".") and ".broken" in name:
            copy = os.path.join(directory, name)
            try:
                with open(copy, "rb") as file:
                    if file.read() == data:
                        return copy
            except OSError:
                continue  # not known to be identical
    copy, number = f"{path}.broken", 1
    while os.path.lexists(copy):
        copy, number = f"{path}.{number}.broken", number + 1
    handle = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with open(handle, "wb") as file:
            os.fchmod(handle, 0o600)
            file.write(data)
            file.flush()
            os.fsync(handle)
    except BaseException:
        with contextlib.suppress(OSError):  # keep the first failure as the reason
            os.unlink(copy)
        raise
    return copy


class Config:
    """A complete, valid set of values. `load_error` tells what a file got wrong."""

    def __init__(self):
        self._values = {key: spec["default"] for key, spec in SCHEMA.items()}
        self.load_error = None
        self._unreadable = False

    @property
    def unreadable(self):
        """True if the file exists but could not be read; `save` then refuses."""
        return self._unreadable

    @classmethod
    def load(cls, path):
        """Read `path`, which is never changed. A missing file gives defaults.

        Every valid value is kept. Invalid, unknown and twice given keys, and the
        keys of a broken rule, get their defaults, and what relies on them is
        switched off. A file that is not a JSON object gives all defaults. In
        both cases `load_error` is set and a copy is kept as `*.broken`, if one
        can be written. A file that cannot be read also gives defaults and sets
        `load_error`. Never raises OSError.
        """
        config = cls()
        try:
            with open(path, "rb") as file:
                data = file.read()
        except FileNotFoundError:
            return config
        except OSError as error:
            config._unreadable = True
            config.load_error = f"{path}: cannot be read, all defaults loaded ({error})"
            return config
        try:
            tree = json.loads(data.decode("utf-8"))
            if not isinstance(tree, dict):
                raise ValueError("it does not hold a JSON object")
        except (ValueError, RecursionError) as error:
            problem = f"not usable, all defaults loaded ({error})"
        else:
            rejected = config._apply_valid(*_flatten(tree))
            if not rejected:
                return config
            problem = "defaults loaded for " + ", ".join(
                f"{key} ({message})" for key, message in rejected.items())
        try:
            kept = f"copy kept as {_keep_copy(path, data)}"
        except OSError as error:
            kept = f"no copy could be made ({error})"
        config.load_error = f"{path}: {problem}; {kept}"
        return config

    def _apply_valid(self, flat, twice):
        """Take over what is valid in a file; return the rest as key to message."""
        rejected = {}
        for key, value in flat.items():
            message = "given twice" if key in twice else _validate(key, value)
            if message:
                rejected[key] = message
            else:
                self._values[key] = _convert(key, value)
        for key, message, other, other_message in list(_broken_rules(self._values)):
            for name, text in ((key, message), (other, other_message)):
                self._values[name] = SCHEMA[name]["default"]
                rejected.setdefault(name, text or message)
        for prefix, switch in _SWITCHED_OFF_BY:
            off = SCHEMA[switch]["default"]
            cause = next((key for key in rejected if f"{key}.".startswith(prefix)), None)
            if cause and self._values[switch] != off:
                self._values[switch] = off
                rejected.setdefault(switch, f"switched off because {cause} was rejected")
        return rejected

    def get(self, key):
        return self._values[key]

    def update(self, changes):
        """A new Config with `changes` applied, or ConfigError and no change."""
        errors, values = {}, dict(self._values)
        for key, value in changes.items():
            message = _validate(key, value)
            if message:
                errors[key] = message
            else:
                values[key] = _convert(key, value)
        for key, message, other, other_message in _broken_rules(values):
            # A rule on a value that is already rejected says nothing new.
            if key in errors or other in errors:
                continue
            if key in changes or other_message is None:
                errors[key] = message
            else:
                errors[other] = other_message
        if errors:
            raise ConfigError(errors)
        new = Config()
        new._values, new.load_error = values, self.load_error
        new._unreadable = self._unreadable
        return new

    def save(self, path):
        """Replace `path` atomically with a file only its owner can read.

        ConfigError while `unreadable`: these values are not the stored ones.
        """
        if self._unreadable:
            raise ConfigError({"file": "not saved: the existing file could not be read "
                                       "and would be lost; fix it and restart"})
        tree = {}
        for key, value in self._values.items():
            group, name = key.split(".")
            tree.setdefault(group, {})[name] = value
        # mkstemp creates the file with mode 0600.
        directory = os.path.dirname(path) or "."
        handle, temporary = tempfile.mkstemp(
            prefix=".config-", suffix=".tmp", dir=directory)
        try:
            with open(handle, "w", encoding="utf-8") as file:
                json.dump(tree, file, indent=2, allow_nan=False)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
        # Without this a power cut can still undo the rename.
        handle = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)

    def public(self):
        """All values by key, with each secret reduced to whether it is set."""
        return {key: {"set": bool(value)} if SCHEMA[key]["secret"] else value
                for key, value in self._values.items()}
