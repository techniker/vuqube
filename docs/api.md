# HTTP API

JSON under `/api`, on `access.host` and `access.port` (8080). Angles are dish angles in
degrees.

## Access

Every route except `POST /api/login` needs the access token, either

- as `Authorization: Bearer <token>`, or
- as the cookie that `POST /api/login` sets. It is HttpOnly and SameSite=Strict, and
  lasts for 30 days or until the token changes.

After 5 wrong tokens from one address in a minute, in logins or `Authorization` headers,
further wrong ones get 429 instead of 401. The right token is always accepted.

`POST`, `PATCH` and `DELETE` need `Content-Type: application/json`. The body may be empty
where no field is required, and is limited to 64 KB. Unknown fields are refused.

## Errors

    {"error": "out_of_limits", "message": "azimuth must be a number from 5 to 355 deg"}

`message` is for people, `error` for programs. With rejected fields there is also
`errors`, an object of field and message.

| Status | `error` |
|---|---|
| 400 | `invalid`, `out_of_limits` |
| 401 | `unauthorized` |
| 403 | `origin`: a WebSocket from another site |
| 404 | `not_found`, `unknown_satellite` |
| 409 | `busy`, `fault` (acknowledge it first), `stopped`, `lease_ended`, `no_power_switch`, `not_trackable`, `not_ready`: an orientation run is not possible, `message` says what to do |
| 413 | `request_entity_too_large` |
| 415 | `content_type` |
| 423 | `locked`: needs the service unlock |
| 429 | `too_many_attempts` |
| 500 | `not_saved`, `backup_failed`, `internal` |
| 502 | `bad_reply` from the dish, `power_switch_failed`, `catalog`: no satellite data to be had |
| 503 | `link_down`, `timeout`, `unreachable` (a stop did not get through: the dish may still be moving) |

## Routes

| Route | Body | Answer |
|---|---|---|
| `POST login` | `{"token": "..."}` | `{"ok": true}` and the cookie |
| `GET status` | | the snapshot, see below |
| `GET log` | | `{"events": [entry], "console": [entry]}`, the last entries of each |
| `GET schema` | | per key: `type`, `default`, `min`, `max`, `unit`, `label`, `group`, `secret`, `options`, `nullable` |
| `GET config` | | `{"config": {key: value}, "restart_required": [key]}` |
| `PATCH config` | `{"limits.el_max": 40}` | as `GET config` |
| `POST goto` | `{"az": 120, "el": 30}`, one or both | the whole degrees sent, `{"az": 120, "el": 30}`; does not wait for arrival |
| `POST nudge` | `{"axis": "az", "direction": "cw"}`; az: cw, ccw; el: up, down | `{"ok": true}` |
| `POST stop` | | `{"held": {"az": 120}, "unconfirmed": {}, "message": "..."}` |
| `POST lnb` | `{"volts": 18, "tone": false}`; 0, 13, 14, 18 V | `{"ok": true}` |
| `POST tune` | `{"mhz": 1200, "sr": 27500, "std": 2, "pol": 0}` | `{"ok": true}`; the dish reports no lock |
| `POST raw` | `{"text": "nvramread"}` | `{"reply": "..."}` |
| `POST unlock` | `{"seconds": 60}`, optional | `{"unlocked_until": 1797911000.0}` |
| `POST lock` | | `{"ok": true}` |
| `POST ack` | | `{"ok": true}` |
| `POST emergency-off` | | `{"ok": true}` once the power switch has confirmed |

Scans, see [below](#scans): `scans` and `satscan`. Satellites, see
[below](#tv-satellites-and-tracking): `tv` and `track`. Motion sensor, see
[below](#motion-sensor-placing-and-scene): `imu` and `scene`.

**config.** A secret is never returned, only `{"set": true}` or `{"set": false}`. Leave it
out of a `PATCH` to keep it. A `PATCH` is applied completely or, if any value is
rejected, not at all. While `mqtt.password` is set, a change of `mqtt.host`, `mqtt.port` or
`mqtt.tls` must contain `mqtt.password` as well, or it is refused with
`{"errors": {"mqtt.password": "must be entered again, ..."}}`, so that the stored password
cannot be sent to another place. `access.token` takes at least 16 characters and no
spaces. `restart_required` lists the keys whose changed values wait for a
restart; they are among `serial.*`, `access.host` and `access.port`.

**stop.** Always show `message`. The dish coasts about 4 deg in azimuth and then returns
to the held position. A stop runs to its end even if the client goes away, as does
`emergency-off`.

**tune.** `std`: 2 DVB-S, 3 DVB-S2, 6 DSS. `pol`: 0 is 18 V, 1 is 13 V, 2 is 18 V with
tone, 3 is 13 V with tone.

## Snapshot

`az`, `compass_az`, `el`, `rf`, `lnb_volts`, `lnb_tone`, `tuner`, `firmware` and `cpld` are
`{"value", "unit", "ts", "available"}`. `ts` is the time of the reading in seconds since
1970. If `available` is false, `value` is old or null. `compass_az` is null while the direction
of the unit is not known: not aligned and no motion sensor.

| Field | |
|---|---|
| `state` | `offline`, `fault`, `scanning`, `moving` or `idle` |
| `link` | `up`, `down`, or `silent`: connected, but no answer |
| `moving`, `targets` | per axis |
| `owner` | the scan that controls the dish, or null |
| `blocking` | the command that keeps the console busy, or null |
| `unlocked_until` | the end of the service unlock, or null |
| `fault` | null or `{"code", "message", "ts", "blocks"}`. If `blocks` is true, no motion until acknowledged; otherwise the next move clears it |
| `off_target` | axes that ended up to 5 deg off their target and were left there, with `message` and `ts`; nothing was stopped |
| `notice` | null or `{"code", "message", "ts", "axes"}`; no motion until it goes by itself |
| `unstopped` | axes that may not have been stopped, with `reason`: cut the power |
| `hard_stop` | whether a power switch is configured |
| `config_warnings` | what was wrong with the configuration file |

## Scans

| Route | Body | Answer |
|---|---|---|
| `GET scans` | | `{"scans": [scan], "progress": {...}}`, the newest first |
| `POST scans/estimate` | as `POST scans` | `{"seconds", "rows", "spec"}`; starts nothing |
| `POST scans` | `mode` (`fast`, `precise`), `az_min`, `az_max`, `el_min`, `el_max`, `el_step`, `az_step`, `settle_s`, `samples`; what is missing comes from the configuration | 201 and the scan |
| `GET scans/{id}` | | the scan |
| `GET scans/{id}/points.csv` | | `row,ts,az,el,rf` |
| `POST scans/{id}/pause`, `resume`, `cancel` | | the scan |
| `DELETE scans/{id}` | | `{"ok": true}` |
| `GET satscan` | | the arc, the satellites and the region to scan |
| `POST satscan` | | 201 and the scan |
| `GET satscan/{id}` | | the peaks of that scan, with candidates |
| `POST satscan/{id}/align` | `{"peak": 0, "longitude": 19.2}` | `heading_offset`, `el_offset` and `changes`, which the client saves with `PATCH config` |

## TV satellites and tracking

Times are seconds since 1970. How tracking works: [tracking.md](tracking.md).

| Route | Body | Answer |
|---|---|---|
| `GET tv` | | `{"problem", "satellites": [{"name", "longitude", "compass_az", "el", "dish_az", "dish_el", "within_reach", "setup"}], "list_problem"}`; `setup` as it would be set automatically |
| `POST tv/lock` | `{"longitude": 19.2}`, optional `volts` (13, 18) and `tone`, automatic without them | `{"ok": true, "setup"}` |
| `POST tv/cancel` | | `{"ok": true}` |
| `GET tv/state` | | `state` (`idle`, `scanning`, `pointing`, `locked`, `signal_lost`, `failed`), `satellite`, `scan_id`, `peak`, `rf`, `background`, `others`, `setup`, `message` |
| `GET track/search?q=iss` | | `{"results": [{"id", "name", "epoch"}], "source": "cache" or "celestrak", "message"}`, at most 100; `q` is a catalogue number or 3 to 40 characters of a name |
| `GET track/groups` | | `{"groups": [{"id", "label", "updated"}]}` |
| `GET track/groups/{id}` | | as `track/search` |
| `GET track/passes/{id}?hours=24` | | `problem`, `message`, `satellite`, `now`, and `passes`: `start`, `end`, `max_el`, `reachable` as `[[from, to]]`, `path` as `[[ts, compass_az, el, dish_az, dish_el]]`; 1 to 72 hours |
| `POST track/start` | `{"id": 25544}` | `{"ok": true}` |
| `POST track/stop` | | `{"ok": true}` |
| `GET track/state` | | `state` (`idle`, `waiting`, `slewing`, `tracking`, `out_of_reach`, `ended`, `failed`), `satellite`, `now`, `target`, `error_deg`, `next_start`, `ends`, `rf`, `message` |

`setup` is null until the LNB is set, else `transponder` (`mhz`, `pol`, `symbol_rate`, `standard`;
or null), `if_mhz` (or null), `volts`, `tone`, `tuned` (whether the receiver is tuned too), `note`
(why not) and `text`.

Search when the user asks for it, not at every key: each new text is a request to CelesTrak,
of which 20 an hour are allowed. `problem` says what keeps the dish from being used; dish
angles are null without an alignment. A pass under way begins now.

## Motion sensor, placing and scene

See [IMU](imu.md). Compass directions are true and clockwise. Any value can be null.

| Route | Body | Answer |
|---|---|---|
| `GET imu` | | see below |
| `POST imu/calibrate` | | `{"ok": true}`; an orientation run has begun, the dish moves |
| `POST imu/calibration` | | the same with a full calibration, at three elevations |
| `POST imu/cancel` | | `{"ok": true}`; a move under way still ends |
| `POST imu/refine` | | `{"ok": true}`; takes over `orientation.refinement` |
| `GET imu/placing?longitude=19.2` | | see below; without `longitude` for the whole arc |
| `GET scene` | | `satellites`, `arc` as `[[compass_az, el]]`, `target` (`kind` `tv` or `track`, `name`, `compass_az`, `el`, `range_km`) or null, `path` as `[[ts, compass_az, el]]`, `limits`, `beam_deg`, `heading_offset`, `el_offset` |

`GET imu` answers:

| Field | |
|---|---|
| `info` | `model`, `firmware`, `port`, `link` (`off`, `searching`, `up`, `silent`), `error` |
| `sample`, `gnss` | the latest values, units as in [IMU](imu.md#signs-and-units); null if there are none |
| `readings` | the same `heading`, `pitch`, `roll`, `acc`, `gyr`, `mag` and `filter_heading` in the axes of the dish, and `true_heading` (x where it looks, y left, z up), with the `imu.mount_*` angles taken into account; `sample` has the axes printed on the sensor |
| `boresight` | `heading`, `el`, `roll`: where the dish looks |
| `site` | `lat`, `lon`, `source` (`gnss`, `manual`, `none`), `age` in s of the last 3D position, `note`: what is doubtful about it |
| `orientation` | `source` (`imu`, `manual`, `none`), `quality` (`live`, `calibrated`, null), `heading_offset`, `el_offset`, `tilt`, `tilt_az` (the low side), `el_reference` (`gravity`, `base`), `accuracy` in deg, `age` in s, `problem`, `refinement` (`name`, `heading_offset`, `el_offset`, `difference`) |
| `calibration` | null, or `ts`, `iron` (the disturbance, axes of the sensor), `before` and `after` (error of the compass in deg), `el_slope` |
| `run` | `state` (`idle`, `running`, `done`, `failed`), `step`, `steps`, `message` |
| `moved` | when the unit was last moved, or null |
| `placing` | as `GET imu/placing`, for the whole arc |

`GET imu/placing` answers with `dead_zone` (`from`, `to`, running clockwise), `level` (`tilt`,
`direction`, `ok`, `partial`: only across the beam), `satellites` (`name`, `longitude`,
`compass_az`, `el`, `ok`, `reason` null, `elevation` or `dead_zone`, `margin` in deg of azimuth to
the dead zone), `target`, `turn` (deg, positive is clockwise seen from above), `ok`, `quality`,
`settling` (being turned or shaken: not reliable yet), `heading_offset`, `message` and `problem`.

## WebSocket

`/api/ws` sends `{"type": ..., "data": ...}`. The only message it takes is
`{"type": "subscribe", "imu": true}`, or `false`, for the messages of type `imu`. An `Origin` header must
match the host.

| `type` | `data` |
|---|---|
| `log` | first message: as `GET log`. Replaces what the client had, since `seq` starts anew with the service |
| `snapshot` | at the start and after every change; a slow client gets only the latest |
| `event`, `console` | one new entry |
| `imu` | only when subscribed, 5 times a second: as `GET imu` |
| `tv`, `track` | at the start and after every change: as `GET tv/state` and `GET track/state` |
| `scan` | `{"type": "progress", "progress": {...}}`, `{"type": "points", "id", "first", "points": [[row, ts, az, el, rf]]}`, whose points replace all from index `first` on, or `{"type": "lagged"}`: updates were lost, read the CSV file again |

An entry is `{"seq": 2, "ts": 1797910619.67, "kind": "warning", "text": "..."}`. Kinds of
events: `info`, `warning`, `fault`. Kinds of the console: `tx`, `rx`.

The connection ends when the service stops or the token changes. MQTT is described in
[mqtt.md](mqtt.md).
