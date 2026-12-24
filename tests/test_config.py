"""Configuration schema, validation and storage."""
import builtins
import errno
import json
import os
import stat
from pathlib import Path

import pytest

from vuqube.config import SCHEMA, Config, ConfigError

DEFAULTS = {
    "serial.port": "/dev/ttyACM0", "serial.reconnect_s": 2,
    "limits.az_min": 5, "limits.az_max": 355,
    "limits.el_min": 17, "limits.el_max": 44,
    "motion.tolerance_deg": 0.8, "motion.timeout_s": 45,
    "telemetry.moving_hz": 5, "telemetry.idle_hz": 1,
    "site.name": "", "site.latitude": None, "site.longitude": None,
    "orientation.heading_offset": 0, "orientation.el_offset": 0,
    "orientation.aligned": False, "orientation.source": "auto",
    "imu.enabled": True, "imu.port": "", "imu.place": "reflector",
    "imu.mount_yaw": 0, "imu.mount_pitch": 0, "imu.mount_roll": 0,
    "imu.auto_calibrate": True,
    "scan.mode": "fast", "scan.el_step": 1, "scan.az_step": 1,
    "scan.settle_s": 0.5, "scan.samples": 3,
    "satscan.band_deg": 4, "satscan.min_snr": 5, "satscan.beam_deg": 3,
    "lnb.type": "universal",
    "mqtt.enabled": False, "mqtt.host": "", "mqtt.port": 1883,
    "mqtt.username": "", "mqtt.password": "", "mqtt.tls": False,
    "mqtt.prefix": "vuqube",
    "access.token": "", "access.host": "0.0.0.0", "access.port": 8080,
    "access.unlock_s": 300,
    "power.method": "none", "power.off_url": "", "power.off_topic": "",
    "power.off_payload": "OFF",
    "display.frame": "dish", "display.colormap": "viridis",
}
SECRETS = {"mqtt.password", "access.token", "power.off_url"}
TOKEN = "0123456789abcdef"


def errors_of(changes, base=None):
    with pytest.raises(ConfigError) as error:
        (base or Config()).update(changes)
    return error.value.errors


def test_defaults():
    assert {key: Config().get(key) for key in SCHEMA} == DEFAULTS


def test_every_key_is_fully_described():
    fields = {"type", "default", "min", "max", "unit", "label", "group",
              "secret", "options", "nullable"}
    for key, spec in SCHEMA.items():
        assert set(spec) == fields, key
        assert spec["group"] == key.split(".")[0]
        assert spec["label"]
        assert spec["secret"] == (key in SECRETS)
    json.dumps(SCHEMA, allow_nan=False)


def test_unknown_key_cannot_be_read():
    with pytest.raises(KeyError):
        Config().get("limits.nope")


def test_update_returns_a_new_config():
    old = Config()
    new = old.update({"limits.el_max": 40, "site.latitude": 52.5})
    assert (new.get("limits.el_max"), new.get("site.latitude")) == (40, 52.5)
    assert (old.get("limits.el_max"), old.get("site.latitude")) == (44, None)
    assert new.update({"site.latitude": None}).get("site.latitude") is None


@pytest.mark.parametrize("key,value", [
    ("limits.az_min", 4), ("limits.az_max", 356),
    ("limits.el_min", 16), ("limits.el_max", 95), ("limits.el_max", 45),
])
def test_limits_can_only_be_narrowed(key, value):
    assert list(errors_of({key: value})) == [key]


@pytest.mark.parametrize("key,value", [
    ("motion.timeout_s", float("nan")),
    ("motion.timeout_s", float("inf")),
    ("site.latitude", float("-inf")),
    ("motion.timeout_s", True),
    ("mqtt.port", False),
    ("mqtt.port", 1883.5),
    ("mqtt.port", "1883"),
    ("mqtt.port", 70000),
    ("mqtt.enabled", 1),
    ("mqtt.host", 5),
    ("mqtt.password", {"set": True}),
    ("mqtt.prefix", ""),
    ("mqtt.prefix", "vuqube/#"),
    ("serial.port", ""),
    ("scan.mode", "slow"),
    ("motion.timeout_s", 10 ** 400),
    ("limits.nope", 1),
    ("motion.tolerance_deg", 0.7),
])
def test_bad_values_are_rejected(key, value):
    assert list(errors_of({key: value})) == [key]


def test_a_stored_tolerance_below_the_accuracy_of_the_dish_becomes_the_default(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"motion": {"tolerance_deg": 0.3, "timeout_s": 60}}')
    config = Config.load(path)
    assert config.get("motion.tolerance_deg") == 0.8 and config.get("motion.timeout_s") == 60
    assert "motion.tolerance_deg" in config.load_error


def test_all_errors_are_collected_and_nothing_changes():
    config = Config()
    errors = errors_of({"limits.el_max": 40, "mqtt.port": 0, "scan.mode": "x",
                        "nope": 1}, config)
    assert set(errors) == {"mqtt.port", "scan.mode", "nope"}
    assert all(isinstance(message, str) and message for message in errors.values())
    assert config.get("limits.el_max") == 44


@pytest.mark.parametrize("axis", ["az", "el"])
def test_minimum_must_stay_below_maximum(axis):
    low, high = f"limits.{axis}_min", f"limits.{axis}_max"
    assert list(errors_of({low: 30, high: 30})) == [high]
    narrowed = Config().update({high: 30})
    assert list(errors_of({low: 35}, narrowed)) == [low]


def test_public_hides_secrets():
    config = Config().update({"mqtt.password": "hunter2"})
    public = config.public()
    assert "hunter2" not in json.dumps(public)
    assert public["mqtt.password"] == {"set": True}
    assert public["access.token"] == {"set": False}
    assert set(public) == set(SCHEMA)
    assert public["mqtt.port"] == 1883


def test_save_and_load(tmp_path):
    path = tmp_path / "config.json"
    Config().update({"mqtt.password": "hunter2", "limits.el_max": 40}).save(path)
    stored = json.loads(path.read_text())
    assert stored["limits"]["el_max"] == 40
    assert stored["mqtt"]["password"] == "hunter2"
    loaded = Config.load(path)
    assert loaded.load_error is None
    assert loaded.get("limits.el_max") == 40
    assert loaded.get("mqtt.password") == "hunter2"


def test_saved_file_is_private(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{}")
    path.chmod(0o644)
    old = os.umask(0)
    try:
        Config().save(path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_failed_save_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    Config().save(path)
    before = path.read_bytes()
    modes = []

    def fail(source, target):
        modes.append(stat.S_IMODE(os.stat(source).st_mode))
        assert os.path.dirname(source) == str(tmp_path)
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        Config().update({"limits.el_max": 40}).save(path)
    assert modes == [0o600]
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_missing_file_means_defaults(tmp_path):
    config = Config.load(tmp_path / "config.json")
    assert config.load_error is None
    assert config.get("limits.el_max") == 44
    assert list(tmp_path.iterdir()) == []


def test_partial_file_is_filled_with_defaults(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"limits": {"el_max": 40}, "mqtt": {}}')
    config = Config.load(path)
    assert config.load_error is None
    assert (config.get("limits.el_max"), config.get("limits.el_min")) == (40, 17)


@pytest.mark.parametrize("key,value", [
    ("mqtt.enabled", True), ("power.method", "http"), ("power.method", "mqtt"),
])
def test_a_switch_needs_its_target(key, value):
    assert list(errors_of({key: value})) == [key]


@pytest.mark.parametrize("switch,value,target,content", [
    ("mqtt.enabled", True, "mqtt.host", "broker.lan"),
    ("power.method", "http", "power.off_url", "http://plug.lan/off"),
    ("power.method", "mqtt", "power.off_topic", "plug/set"),
])
def test_a_switch_with_its_target_is_accepted_and_keeps_it(switch, value, target, content):
    config = Config().update({switch: value, target: content})
    assert config.get(switch) == value
    assert list(errors_of({target: ""}, config)) == [target]
    assert list(errors_of({switch: value, target: ""})) == [target]


def test_access_token_is_empty_or_long_enough():
    assert list(errors_of({"access.token": TOKEN[:15]})) == ["access.token"]
    config = Config().update({"access.token": TOKEN})
    assert config.update({"access.token": ""}).get("access.token") == ""


def test_power_off_url_is_hidden():
    config = Config().update({"power.off_url": "http://admin:hunter2@plug.lan/off"})
    assert config.public()["power.off_url"] == {"set": True}
    assert "hunter2" not in json.dumps(config.public())


def write(tmp_path, tree):
    path = tmp_path / "config.json"
    path.write_text(tree if isinstance(tree, str) else json.dumps(tree))
    return path


def test_one_invalid_value_keeps_the_others(tmp_path):
    path = write(tmp_path, {
        "access": {"token": TOKEN}, "limits": {"el_max": 30, "az_min": 100},
        "mqtt": {"port": 0}, "surprise": {"key": 1},
    })
    config = Config.load(path)
    assert config.get("access.token") == TOKEN
    assert (config.get("limits.el_max"), config.get("limits.az_min")) == (30, 100)
    assert config.get("mqtt.port") == 1883
    assert "mqtt.port" in config.load_error
    assert "surprise" in config.load_error
    assert "access.token" not in config.load_error
    assert "limits." not in config.load_error


@pytest.mark.parametrize("tree,reset,kept", [
    ({"limits": {"az_min": 200, "az_max": 100, "el_max": 30}},
     ["limits.az_min", "limits.az_max"], {"limits.el_max": 30}),
    ({"limits": {"el_min": 40, "el_max": 30, "az_max": 100}},
     ["limits.el_min", "limits.el_max"], {"limits.az_max": 100}),
    ({"limits": {"el_min": 44}}, ["limits.el_min", "limits.el_max"], {}),
    ({"mqtt": {"enabled": True, "port": 8883}},
     ["mqtt.enabled", "mqtt.host"], {"mqtt.port": 8883}),
    ({"power": {"method": "http", "off_topic": "plug/set"}},
     ["power.method", "power.off_url"], {"power.off_topic": "plug/set"}),
    ({"power": {"method": "mqtt", "off_url": "http://plug.lan"}},
     ["power.method", "power.off_topic"], {"power.off_url": "http://plug.lan"}),
])
def test_broken_rule_resets_only_its_keys(tmp_path, tree, reset, kept):
    config = Config.load(write(tmp_path, tree))
    for key in reset:
        assert config.get(key) == DEFAULTS[key]
        assert key in config.load_error
    for key, value in kept.items():
        assert config.get(key) == value


def test_load_error_never_shows_secrets(tmp_path):
    path = write(tmp_path, {
        "access": {"token": "hunter2"}, "mqtt": {"password": ["hunter3"]},
        "power": {"off_url": 4711},
    })
    config = Config.load(path)
    for key in SECRETS:
        assert key in config.load_error
    for secret in ("hunter2", "hunter3", "4711"):
        assert secret not in config.load_error


def test_key_given_flat_and_nested_uses_the_default(tmp_path):
    path = write(tmp_path, {"limits": {"el_max": 30, "az_min": 100},
                            "limits.el_max": 40})
    config = Config.load(path)
    assert config.get("limits.el_max") == 44
    assert config.get("limits.az_min") == 100
    assert "limits.el_max" in config.load_error


@pytest.mark.parametrize("content", [
    b"", b"{not json", b"\xff\xfe", b"[1]", b"[" * 100000,
])
def test_unparsable_file_loads_all_defaults(tmp_path, content):
    path = tmp_path / "config.json"
    path.write_bytes(content)
    config = Config.load(path)
    assert config.load_error
    assert {key: config.get(key) for key in SCHEMA} == DEFAULTS
    assert path.read_bytes() == content
    assert (tmp_path / "config.json.broken").read_bytes() == content


@pytest.mark.parametrize("content", ["junk", '{"mqtt": {"port": 0}}'])
def test_every_start_reports_again_without_piling_up_copies(tmp_path, content):
    path = write(tmp_path, content)
    path.chmod(0o644)
    before = path.stat()
    old = os.umask(0)
    try:
        errors = [Config.load(path).load_error for _ in range(3)]
    finally:
        os.umask(old)
    assert all(errors) and len(set(errors)) == 1
    after = path.stat()
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
        before.st_ino, before.st_mode, before.st_mtime_ns)
    assert path.read_text() == content
    copies = list(tmp_path.glob("*.broken*"))
    assert copies == [tmp_path / "config.json.broken"]
    assert stat.S_IMODE(copies[0].stat().st_mode) == 0o600


def test_saving_resolves_the_problem(tmp_path):
    path = write(tmp_path, {"mqtt": {"port": 0}})
    Config.load(path).save(path)
    assert Config.load(path).load_error is None


def test_earlier_broken_copies_are_never_overwritten(tmp_path):
    path = tmp_path / "config.json"
    for content in ("first", "second", "third", "first"):
        path.write_text(content)
        Config.load(path)
    kept = sorted(file.read_text() for file in tmp_path.glob("*.broken"))
    assert kept == ["first", "second", "third"]


def test_identical_copy_is_found_after_an_earlier_one_is_deleted(tmp_path):
    path = tmp_path / "config.json"
    for content in ("first", "second"):
        path.write_text(content)
        Config.load(path)
    (tmp_path / "config.json.broken").unlink()
    Config.load(path)
    assert [file.name for file in tmp_path.glob("*.broken")] == ["config.json.1.broken"]


def test_save_syncs_the_directory_after_replacing(tmp_path, monkeypatch):
    events = []
    fsync, replace = os.fsync, os.replace

    def spy_fsync(handle):
        events.append("dir" if stat.S_ISDIR(os.fstat(handle).st_mode) else "file")
        fsync(handle)

    def spy_replace(source, target):
        events.append("replace")
        replace(source, target)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)
    Config().save(tmp_path / "config.json")
    assert events == ["file", "replace", "dir"]


def test_load_error_survives_an_update(tmp_path):
    config = Config.load(write(tmp_path, "junk"))
    assert config.update({"limits.el_max": 40}).load_error == config.load_error


def refuse(code):
    def fail(*args, **kwargs):
        raise OSError(code, os.strerror(code))
    return fail


# A read-only directory refuses the new file; a full disk fails while writing it.
@pytest.mark.parametrize("call,code", [("open", errno.EROFS), ("fsync", errno.ENOSPC)])
def test_load_survives_a_copy_that_cannot_be_written(tmp_path, monkeypatch, call, code):
    path = write(tmp_path, {"access": {"token": TOKEN}, "mqtt": {"port": 0}})
    before = path.read_bytes()
    monkeypatch.setattr(os, call, refuse(code))
    config = Config.load(path)
    assert config.get("access.token") == TOKEN
    assert "mqtt.port" in config.load_error
    assert "no copy" in config.load_error
    assert os.strerror(code) in config.load_error
    assert TOKEN not in config.load_error
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == before


def unreadable(monkeypatch, refused):
    """Make reading the file `refused` fail with an I/O error."""
    def fake(file, *args, **kwargs):
        if file == refused:
            refuse(errno.EIO)()
        return builtins.open(file, *args, **kwargs)

    monkeypatch.setattr("vuqube.config.open", fake, raising=False)


def test_unreadable_file_gives_defaults_and_is_left_alone(tmp_path, monkeypatch):
    path = write(tmp_path, {"limits": {"el_max": 30}})
    before = path.stat()
    unreadable(monkeypatch, path)
    config = Config.load(path)
    assert {key: config.get(key) for key in SCHEMA} == DEFAULTS
    assert "cannot be read" in config.load_error
    assert os.strerror(errno.EIO) in config.load_error
    assert list(tmp_path.iterdir()) == [path]
    after = path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino, before.st_size, before.st_mtime_ns)


def test_unreadable_earlier_copy_does_not_stop_a_new_one(tmp_path, monkeypatch):
    path = write(tmp_path, "junk")
    old = tmp_path / "config.json.broken"
    old.write_text("older")
    unreadable(monkeypatch, str(old))
    config = Config.load(path)
    assert "config.json.1.broken" in config.load_error
    assert (tmp_path / "config.json.1.broken").read_text() == "junk"


def test_rejected_tls_setting_does_not_leave_the_password_unprotected(tmp_path):
    config = Config.load(write(tmp_path, {
        "mqtt": {"enabled": True, "host": "b", "password": "x", "tls": "true"}}))
    assert config.get("mqtt.enabled") is False
    assert (config.get("mqtt.host"), config.get("mqtt.password")) == ("b", "x")
    assert "mqtt.tls" in config.load_error
    assert "mqtt.enabled (switched off because mqtt.tls was rejected)" in config.load_error


@pytest.mark.parametrize("tree,switch,off,kept", [
    ({"mqtt": {"enabled": True, "host": "b", "port": 0, "username": "u"}},
     "mqtt.enabled", False, {"mqtt.host": "b", "mqtt.username": "u"}),
    ({"mqtt": {"enabled": True, "host": "b", "tsl": True}},
     "mqtt.enabled", False, {"mqtt.host": "b"}),
    ({"power": {"method": "http", "off_url": "http://plug.lan", "off_payload": 0}},
     "power.method", "none", {"power.off_url": "http://plug.lan"}),
    ({"orientation": {"aligned": True, "heading_offset": 999, "el_offset": 2}},
     "orientation.aligned", False, {"orientation.el_offset": 2}),
    ({"orientation": {"aligned": True, "heading_offset": 90, "el_offset": "1"}},
     "orientation.aligned", False, {"orientation.heading_offset": 90}),
])
def test_rejected_value_switches_off_what_depends_on_it(tmp_path, tree, switch, off, kept):
    config = Config.load(write(tmp_path, tree))
    assert config.get(switch) == off
    assert f"{switch} (switched off because " in config.load_error
    for key, value in kept.items():
        assert config.get(key) == value


def test_unrelated_rejection_leaves_the_switches_on(tmp_path):
    config = Config.load(write(tmp_path, {
        "mqtt": {"enabled": True, "host": "b"},
        "power": {"method": "mqtt", "off_topic": "plug/set"},
        "orientation": {"aligned": True}, "limits": {"el_max": 95},
    }))
    assert config.get("mqtt.enabled") is True
    assert config.get("power.method") == "mqtt"
    assert config.get("orientation.aligned") is True
    assert "switched off" not in config.load_error


def test_a_switch_that_was_off_is_not_reported(tmp_path):
    config = Config.load(write(tmp_path, {"mqtt": {"port": 0}}))
    assert "mqtt.enabled" not in config.load_error


def test_unreadable_file_is_flagged_and_never_overwritten(tmp_path, monkeypatch):
    path = write(tmp_path, {"limits": {"el_max": 30}})
    before = path.read_bytes()
    unreadable(monkeypatch, path)
    config = Config.load(path)
    updated = config.update({"limits.el_max": 40})
    assert config.unreadable is True and updated.unreadable is True
    for candidate in (config, updated):
        with pytest.raises(ConfigError) as error:
            candidate.save(path)
        assert list(error.value.errors) == ["file"]
        assert "could not be read" in error.value.errors["file"]
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]

    monkeypatch.undo()
    reloaded = Config.load(path)
    assert reloaded.unreadable is False
    reloaded.save(path)


@pytest.mark.parametrize("content", [None, "junk", '{"mqtt": {"port": 0}}', "{}"])
def test_only_an_unreadable_file_is_flagged(tmp_path, content):
    path = tmp_path / "config.json"
    if content is not None:
        path.write_text(content)
    config = Config.load(path)
    assert config.unreadable is False
    config.save(path)


def test_unreadable_flag_cannot_be_set():
    assert Config().unreadable is False
    with pytest.raises(AttributeError):
        Config().unreadable = True


def test_every_setting_is_documented():
    text = (Path(__file__).parent.parent / "docs" / "configuration.md").read_text()
    assert [key for key in SCHEMA if f"`{key}`" not in text] == []
