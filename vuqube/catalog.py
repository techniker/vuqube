"""Orbital elements from CelesTrak, on demand and with a small cache.

CelesTrak's usage policy (https://celestrak.org/usage-policy.php) shapes this: CSV and
compressed, only what is needed, nothing twice within 2 hours, and no further requests
for a while after any answer other than success.

All methods may block on the network or the SD card: call them in a thread.
"""
import csv
import hashlib
import http.client
import io
import json
import logging
import math
import os
import re
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

HOST = "celestrak.org"
GROUPS = {"stations": "Space stations", "visual": "Brightest", "weather": "Weather",
          "amateur": "Amateur radio", "geo": "Geostationary"}

MIN_AGE = 2 * 3600       # s between two downloads of the same data
GOOD_FOR = 12 * 3600     # s for which elements of one satellite are used as they are
MAX_REQUESTS = 20        # per hour
MAX_ANSWER = 512 * 1024  # bytes, about 3000 satellites
MAX_CACHE = 4 * 1024 * 1024
MAX_FILES = 60
MAX_RESULTS = 100
SOCKET_TIMEOUT, TOTAL_TIMEOUT = 8, 20  # s
_LONGEST_PAUSE = 24 * 3600
_NAME = re.compile(r"[A-Z0-9 ()\[\]./+&*'#:_-]{3,40}")

_NUMBERS = ("MEAN_MOTION", "ECCENTRICITY", "INCLINATION", "RA_OF_ASC_NODE",
            "ARG_OF_PERICENTER", "MEAN_ANOMALY", "BSTAR", "MEAN_MOTION_DOT",
            "MEAN_MOTION_DDOT")
_FIELDS = ("NORAD_CAT_ID", "OBJECT_NAME", "EPOCH", *_NUMBERS)


class CatalogError(Exception):
    """No usable answer from CelesTrak. `pause` is how long to ask nothing at all, in s."""

    def __init__(self, message, pause=0):
        super().__init__(message)
        self.pause = pause


class UnknownSatellite(CatalogError):
    pass


def epoch_seconds(text):
    """Unix seconds of an epoch such as 2026-12-21T04:12:55.123456, which is UTC."""
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


def _checked(row):
    """The fields that are used of one satellite, or None if they make no sense."""
    try:
        result = {name: row[name].strip() for name in _FIELDS}
        values = {name: float(result[name]) for name in _NUMBERS}
        number = int(result["NORAD_CAT_ID"])
        epoch_seconds(result["EPOCH"])
    except (KeyError, ValueError, AttributeError, TypeError, OverflowError):
        return None
    if not all(map(math.isfinite, values.values())) or not 0 < number < 10 ** 9 \
            or not 0 <= values["ECCENTRICITY"] < 1 or not 0 < values["MEAN_MOTION"] < 20:
        return None
    name = "".join(c for c in result["OBJECT_NAME"] if c.isprintable())[:60]
    return result | {"NORAD_CAT_ID": str(number), "OBJECT_NAME": name or str(number)}


def parse(text):
    """The usable satellites of a CSV answer; CatalogError if it is something else."""
    if text.strip().lower().startswith("no gp data found"):
        return []
    try:
        reader = csv.DictReader(io.StringIO(text))
        if not set(_FIELDS) <= set(reader.fieldnames or ()):
            raise CatalogError("CelesTrak sent something other than orbital data", 1800)
        records = [record for row in reader if (record := _checked(row))]
    except csv.Error:
        raise CatalogError("CelesTrak sent damaged data", 1800) from None
    if not records:
        raise CatalogError("CelesTrak sent no usable orbital data", 1800)
    return records


def _unpack(data):
    unpacker = zlib.decompressobj(wbits=31)  # gzip
    result = unpacker.decompress(data, MAX_ANSWER + 1)
    if len(result) <= MAX_ANSWER and not unpacker.eof:
        raise CatalogError("the answer of CelesTrak was cut off", 120)
    return result


def download(query, value):
    """The answer to one query as text. Redirects are not followed."""
    from urllib.parse import urlencode
    connection = http.client.HTTPSConnection(HOST, timeout=SOCKET_TIMEOUT)
    too_much = CatalogError("that is too much data for this machine: be more specific")
    try:
        deadline = time.monotonic() + TOTAL_TIMEOUT
        connection.request(
            "GET", "/NORAD/elements/gp.php?" + urlencode({query: value, "FORMAT": "csv"}),
            headers={"User-Agent": "satellite-tracker/1.0", "Accept-Encoding": "gzip"})
        response = connection.getresponse()
        data = b""
        while chunk := response.read1(16384):
            data += chunk
            if len(data) > MAX_ANSWER:
                raise too_much
            if time.monotonic() > deadline:
                raise CatalogError("CelesTrak answers too slowly", 300)
        if response.getheader("Content-Encoding", "").lower() == "gzip":
            data = _unpack(data)
            if len(data) > MAX_ANSWER:
                raise too_much
    except (OSError, http.client.HTTPException, zlib.error) as error:
        reason = getattr(error, "strerror", None) or type(error).__name__
        raise CatalogError(f"CelesTrak cannot be reached ({reason})", 120) from None
    finally:
        connection.close()
    text = data.decode("utf-8", "replace")
    if response.status == 200 or \
            response.status == 404 and text.strip().lower().startswith("no gp data found"):
        return text
    raise CatalogError(f"CelesTrak refused the request with status {response.status}",
                       1800 if response.status >= 500 else MIN_AGE)


def _ago(seconds):
    if seconds < 5400:
        return f"{max(0, round(seconds / 60))} min"
    return f"{round(seconds / 3600)} h" if seconds < 172800 else f"{round(seconds / 86400)} days"


def summary(record):
    return {"id": int(record["NORAD_CAT_ID"]), "name": record["OBJECT_NAME"],
            "epoch": record["EPOCH"] + "Z"}


class Catalog:
    """The answers are kept as CSV files; the time of a file is that of its download.

    `state.json` holds what must outlast a restart: when each thing was last asked for,
    and until when nothing may be asked.
    """

    def __init__(self, data_dir, download=download, now=time.time):
        self._root = Path(data_dir) / "celestrak"
        self._download = download
        self._now = now
        self._lock = threading.Lock()
        self._state = {"asked": {}, "pause_until": 0, "failures": 0, "reason": ""}
        try:
            stored = json.loads((self._root / "state.json").read_text())
            asked = {str(k): float(v) for k, v in stored["asked"].items()}
            self._state = {"asked": asked, "pause_until": float(stored["pause_until"]),
                           "failures": int(stored["failures"]),
                           "reason": str(stored["reason"])}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            log.warning("the state of the satellite cache is not usable: %s", error)

    # What the routes need: (records, source, message)

    def search(self, text):
        """Satellites whose name contains `text`, or the one with that number."""
        text = " ".join(text.upper().split())
        if text.isascii() and text.isdigit():
            if not 0 < int(text) < 10 ** 9:
                raise ValueError("a catalogue number has 1 to 9 digits")
            number = str(int(text))
            query = "CATNR", number, f"id-{number}"
            local = lambda: self._find(number)  # noqa: E731
        elif _NAME.fullmatch(text):
            digest = hashlib.sha256(text.encode()).hexdigest()[:16]
            query = "NAME", text, f"name-{digest}"
            local = lambda: self._matching(text)  # noqa: E731
        else:
            raise ValueError("search for a catalogue number, or for 3 to 40 letters, digits "
                             "and signs of a name")
        with self._lock:
            records, source, message = self._get(*query, MIN_AGE, local)
        records = sorted(records, key=lambda r: (not r["OBJECT_NAME"].startswith(text),
                                                 int(r["NORAD_CAT_ID"])))
        if len(records) > MAX_RESULTS:
            records = records[:MAX_RESULTS]
            message = " ".join(filter(None, [f"Only the first {MAX_RESULTS} are shown.",
                                             message]))
        return records, source, message

    def groups(self):
        return [{"id": id, "label": label, "updated": self._time(f"group-{id}")}
                for id, label in GROUPS.items()]

    def group(self, id):
        with self._lock:
            return self._get("GROUP", id, f"group-{id}", MIN_AGE, lambda: ([], None))

    def elements(self, number):
        """(record, message) of one satellite; UnknownSatellite or CatalogError."""
        number = str(number)
        with self._lock:
            records, _, message = self._get("CATNR", number, f"id-{number}", GOOD_FOR,
                                            lambda: self._find(number))
        if not records:
            raise UnknownSatellite(message or "CelesTrak has no orbital data for this number")
        return records[0], message

    # Cache

    def _get(self, query, value, key, good_for, local):
        """Cached data that is young enough, else a download, else older data."""
        now = self._now()
        fetched = self._time(key)
        records = None if fetched is None else self._read(key)
        if records is None or not self._is_young(fetched, good_for):
            # The same satellite may be in the answer to another query.
            others, their_time = local()
            if others and (records is None or their_time > fetched):
                if query == "CATNR" or records is None:
                    records, fetched = others, their_time
        complete = query == "CATNR" or fetched == self._time(key)
        if records is not None and complete and self._is_young(fetched, good_for):
            return records, "cache", self._age_note(now - fetched)
        try:
            return self._fetch(query, value, key), "celestrak", None
        except CatalogError as error:
            if records is None:
                return [], "cache", f"{error}. Nothing is stored for this."
            return records, "cache", f"{error}. {self._age_note(now - fetched, True)}"

    def _is_young(self, fetched, limit):
        # A time in the future means that the clock was wrong once.
        return fetched is not None and -86400 < self._now() - fetched < limit

    @staticmethod
    def _age_note(seconds, always=False):
        if seconds < MIN_AGE and not always:
            return None
        return f"Stored data, downloaded {_ago(seconds)} ago."

    def _fetch(self, query, value, key):
        now, state = self._now(), self._state
        if now < state["pause_until"] < now + _LONGEST_PAUSE + 60:
            raise CatalogError(f"{state['reason']}; not asked again for "
                               f"{_ago(state['pause_until'] - now)}")
        state["asked"] = asked = {k: t for k, t in state["asked"].items()
                                  if now - MIN_AGE < t < now + 86400}
        if key in asked:
            raise CatalogError("CelesTrak was asked for this less than 2 hours ago")
        if sum(t > now - 3600 for t in asked.values()) >= MAX_REQUESTS:
            raise CatalogError("too many different requests to CelesTrak within an hour")
        asked[key] = now
        self._save_state()  # before asking, so that a crash does not repeat it
        try:
            records = parse(self._download(query, value))
            if query == "CATNR":
                records = [r for r in records if r["NORAD_CAT_ID"] == value]
        except CatalogError as error:
            log.warning("%s", error)
            if error.pause:
                pause = min(error.pause * 2 ** min(state["failures"], 10), _LONGEST_PAUSE)
                state.update(pause_until=now + pause, reason=str(error),
                             failures=state["failures"] + 1)
                if error.pause < 1800:  # it never got there, so it may be asked again
                    del asked[key]
            self._save_state()
            raise
        state.update(pause_until=0, failures=0, reason="")
        self._save_state()
        self._store(key, records)
        return records

    def _path(self, key):
        return self._root / f"{key}.csv"

    def _time(self, key):
        try:
            return self._path(key).stat().st_mtime
        except OSError:
            return None

    def _read(self, key):
        try:
            with open(self._path(key), encoding="utf-8", newline="") as file:
                return [record for row in csv.DictReader(file) if (record := _checked(row))]
        except (OSError, ValueError, csv.Error):
            return None

    def _files(self):
        """(time, key), the newest first."""
        try:
            found = [(path.stat().st_mtime, path.stem) for path in self._root.glob("*.csv")]
        except OSError:
            return []
        return sorted(found, reverse=True)

    def _find(self, number):
        """([record], time) of the newest data with this satellite."""
        needle = number.encode() + b","
        for fetched, key in self._files():
            try:
                if needle not in self._path(key).read_bytes():
                    continue
            except OSError:
                continue
            for record in self._read(key) or ():
                if record["NORAD_CAT_ID"] == number:
                    return [record], fetched
        return [], None

    def _matching(self, text):
        """(records, time of the oldest file used) of stored satellites with this name."""
        found, oldest = {}, None
        for fetched, key in self._files():
            hits = [r for r in self._read(key) or () if text in r["OBJECT_NAME"].upper()]
            for record in hits:
                if found.setdefault(record["NORAD_CAT_ID"], record) is record:
                    oldest = fetched
        return list(found.values()), oldest

    def _write(self, path, text):
        try:
            self._root.mkdir(mode=0o700, exist_ok=True)
            new = path.with_suffix(".new")
            new.write_text(text, encoding="utf-8")
            os.replace(new, path)
        except OSError as error:
            log.warning("the satellite cache cannot be written: %s", error)
            return False
        return True

    def _save_state(self):
        self._write(self._root / "state.json", json.dumps(self._state))

    def _store(self, key, records):
        text = io.StringIO()
        writer = csv.DictWriter(text, _FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
        path = self._path(key)
        if self._write(path, text.getvalue()):
            now = self._now()
            os.utime(path, (now, now))
        self._prune()

    def _prune(self):
        """Drop the oldest files beyond the limits, but nothing that may not be asked again."""
        total = 0
        for count, (fetched, key) in enumerate(self._files(), 1):
            path = self._path(key)
            try:
                total += path.stat().st_size
                if (total > MAX_CACHE or count > MAX_FILES) \
                        and self._now() - fetched > MIN_AGE:
                    path.unlink()
            except OSError:
                pass
