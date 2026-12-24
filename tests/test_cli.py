"""The command line against a stand-in for the service, and the start of the service."""
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from vuqube import cli


@pytest.fixture
def service(monkeypatch):
    """Answers with `status, body` and keeps the requests."""
    class Handler(BaseHTTPRequestHandler):
        def answer(self):
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size) or "null")
            server.requests.append((self.command, self.path, body,
                                    self.headers["Authorization"]))
            status, reply = server.answers.get(self.path, server.reply)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())
        do_GET = do_POST = do_PATCH = answer

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.answers, server.reply = [], {}, (200, {"ok": True})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("VUQUBE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("VUQUBE_TOKEN", "secret")
    yield server
    server.shutdown()
    server.server_close()


def test_success(service, capsys):
    service.reply = 200, {"az": 120}
    assert cli.main(["goto", "--az", "120", "--json"]) == 0
    assert service.requests == [("POST", "/api/goto", {"az": 120.0}, "Bearer secret")]
    assert json.loads(capsys.readouterr().out) == {"az": 120}


def test_exit_codes(service, capsys):
    service.reply = 409, {"error": "busy", "message": "the dish is in use"}
    assert cli.main(["nudge", "up"]) == cli.REFUSED
    assert "the dish is in use" in capsys.readouterr().err
    service.reply = 503, {"error": "link_down", "message": "not connected"}
    assert cli.main(["stop"]) == cli.UNREACHABLE
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{unused.getsockname()[1]}"
    assert cli.main(["status", "--url", url]) == cli.UNREACHABLE
    with pytest.raises(SystemExit) as wrong_usage:
        cli.main(["nudge", "sideways"])
    assert wrong_usage.value.code == cli.REFUSED


def test_config_set_sends_one_typed_request(service, monkeypatch, capsys):
    service.reply = 200, {"config": {}, "restart_required": []}
    service.answers["/api/schema"] = 200, {
        "mqtt.username": {"type": "str"}, "mqtt.tls": {"type": "bool"},
        "mqtt.password": {"type": "str", "secret": True}}
    monkeypatch.setattr("sys.stdin", io.StringIO("hush=1\n"))
    assert cli.main(["config", "set", "mqtt.username=12", "mqtt.tls=true",
                     "mqtt.password=-"]) == 0
    assert service.requests[-1][:3] == ("PATCH", "/api/config", {
        "mqtt.username": "12", "mqtt.tls": True, "mqtt.password": "hush=1"})
    count = len(service.requests)
    assert cli.main(["config", "set", "mqtt.password=typed"]) == cli.REFUSED
    assert [r[0] for r in service.requests[count:]] == ["GET"]
    assert "typed" not in capsys.readouterr().err


PROGRESS = {"id": "s1", "state": "running", "percent": 40.0, "row": 3, "rows": 6,
            "eta_s": 300, "message": ""}


def test_scan_start_shows_the_estimate_and_watches(service, monkeypatch, capsys):
    spec = {"mode": "fast", "az_min": 60, "az_max": 180, "el_min": 20, "el_max": 40}
    service.answers["/api/scans/estimate"] = 200, {"seconds": 600, "rows": 6, "spec": spec}
    service.answers["/api/scans"] = 200, {"id": "s1", "progress": PROGRESS}

    def finish(_):
        service.answers["/api/scans"] = 200, {"progress": PROGRESS | {"state": "done"}}
    monkeypatch.setattr(cli.time, "sleep", finish)
    assert cli.main(["scan", "start", "--az", "60", "180", "--watch"]) == 0
    assert service.requests[0][1:3] == ("/api/scans/estimate", {"az_min": 60, "az_max": 180})
    assert service.requests[1][:3] == ("POST", "/api/scans", spec)
    out, err = capsys.readouterr()
    assert "about 10 min" in err and "40 %" in err and "5 min left" in err and "done" in out


def test_a_scan_that_pauses_while_watched_is_not_a_success(service, capsys):
    service.answers["/api/scans/s1/resume"] = 200, {"id": "s1"}
    service.answers["/api/scans"] = 200, {"progress": PROGRESS | {
        "state": "paused", "message": "the link is down"}}
    assert cli.main(["scan", "resume", "s1", "--watch"]) == cli.REFUSED
    assert "the link is down" in capsys.readouterr().err


def test_only_save_changes_the_alignment(service, capsys):
    changes = {"orientation.aligned": True}
    service.answers["/api/satscan/s1/align"] = 200, {
        "heading_offset": 10.0, "el_offset": 1.0, "changes": changes}
    align = ["satscan", "align", "s1", "0", "-13.0"]
    assert cli.main(align) == 0
    assert "heading offset" in capsys.readouterr().out
    assert [r[2] for r in service.requests] == [{"peak": 0, "longitude": -13.0}]
    assert cli.main([*align, "--save"]) == 0
    assert service.requests[-1][:3] == ("PATCH", "/api/config", changes)


def test_the_token_file(service, monkeypatch, tmp_path):
    monkeypatch.delenv("VUQUBE_TOKEN")
    monkeypatch.setattr(cli, "TOKEN_FILE", tmp_path / "token")
    assert cli.main(["stop"]) == cli.REFUSED and not service.requests
    (tmp_path / "token").write_text("from-file\n")
    service.reply = 200, {"message": "nothing was moving"}
    assert cli.main(["stop"]) == 0
    assert service.requests[0][3] == "Bearer from-file"


def token_of(data, capsys):
    capsys.readouterr()
    assert cli.main(["token", "--data", str(data)]) == 0
    return capsys.readouterr().out.strip()


def test_a_token_is_made_once_and_never_logged(tmp_path, capsys, caplog):
    caplog.set_level("INFO")
    path = tmp_path / "config.json"
    assert cli.main(["token", "--data", str(tmp_path)]) == cli.REFUSED
    token = cli.prepare_config(path, tmp_path).get("access.token")
    assert len(token) >= 32 and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert token_of(tmp_path, capsys) == token
    assert cli.prepare_config(path, tmp_path).get("access.token") == token
    assert "vuqube token" in caplog.text and token not in caplog.text


def test_an_unreadable_configuration_gets_a_temporary_token(tmp_path, capsys, caplog):
    path = tmp_path / "config.json"
    path.mkdir()  # cannot be read, not even by root
    first, second = (cli.prepare_config(path, tmp_path).get("access.token") for _ in "12")
    temporary = tmp_path / cli.TEMPORARY_TOKEN
    assert first != second == token_of(tmp_path, capsys)
    assert stat.S_IMODE(temporary.stat().st_mode) == 0o600
    assert str(temporary) in caplog.text and second not in caplog.text
    path.rmdir()
    cli.prepare_config(path, tmp_path)
    assert not temporary.exists()


def test_the_service_starts_serves_and_ends(tmp_path, monkeypatch, capsys):
    cli.prepare_config(tmp_path / "config.json", tmp_path)
    monkeypatch.setenv("VUQUBE_TOKEN", token_of(tmp_path, capsys))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "vuqube.cli", "serve", "--sim", "--data", str(tmp_path),
         "--port", str(port)], stderr=subprocess.PIPE, text=True,
        cwd=os.path.dirname(os.path.dirname(cli.__file__)))
    try:
        end = time.monotonic() + 20
        while (code := cli.main(["status", "--url", f"http://127.0.0.1:{port}"])) \
                == cli.UNREACHABLE and time.monotonic() < end:
            time.sleep(0.1)
        assert code == 0 and "link up" in capsys.readouterr().out
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=20)[1]
    finally:
        process.kill()
    assert process.returncode == 0 and "Traceback" not in output


def test_satellite_commands(service, capsys):
    service.answers["/api/track/search?q=low+one"] = 200, {
        "results": [{"id": 25544, "name": "LOW ONE", "epoch": "2026-12-21T12:00:00.000Z"}],
        "source": "cache", "message": "Stored data, downloaded 5 h ago."}
    assert cli.main(["track", "search", "low", "one"]) == 0
    shown = capsys.readouterr().out
    assert "25544" in shown and "5 h ago" in shown
    assert cli.main(["track", "start", "25544"]) == 0
    assert service.requests[-1][:3] == ("POST", "/api/track/start", {"id": 25544})
    assert cli.main(["tv", "lock", "19.2", "--volts", "18", "--no-tone"]) == 0
    assert service.requests[-1][:3] == ("POST", "/api/tv/lock", {
        "longitude": 19.2, "volts": 18, "tone": False})
