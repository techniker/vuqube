# MQTT

The service connects to an external broker when `mqtt.enabled` is set. Settings:
`mqtt.host`, `mqtt.port`, `mqtt.username`, `mqtt.password`, `mqtt.tls` and
`mqtt.prefix` (default `vuqube`). Changing them reconnects without a restart. A
broker that is away does not hold up the service; it keeps trying to connect.

## Security

Anyone who may publish to `<prefix>/cmd/#` can move the dish. On a shared
broker:

- turn on TLS (`mqtt.tls`, usually port 8883). The broker's certificate must be
  trusted by the system's certificate store and match `mqtt.host`;
- give the service its own user name and password, and refuse anonymous clients;
- restrict the topics with broker access rules. With mosquitto:

      user vuqube
      topic readwrite vuqube/#

      user operator
      topic write vuqube/cmd/#
      topic read vuqube/#

## State topics

All retained, sent when something changes, at most twice a second per topic.

| Topic | Content |
|---|---|
| `status` | `online` or `offline`; `offline` is also the last will |
| `state/position` | state, link, az, compass_az, el, moving, targets, fault, notice, off_target, unstopped |
| `state/signal` | rf |
| `state/lnb` | lnb_volts, lnb_tone |
| `state/receiver` | tuner, firmware, cpld |
| `scan/progress` | progress of the present scan |
| `scan/result` | the progress record of a scan that has ended |

Measured values look like
`{"value": 82.04, "unit": "deg", "ts": 1797910619.67, "available": true}`. A value
with `available` false is the last one known, not a current one. `ts` alone does
not count as a change, so check `status` and `link` to see that values are live.

`unstopped` not being empty means an axis could not be stopped: cut the power.

## Commands

Publish JSON to `<prefix>/cmd/<name>`. The answer arrives on
`<prefix>/reply/<id>`, where `id` is your request id (letters, digits, `.`, `_`,
`-`, at most 64). Without a usable id the answer goes to `reply/_`.

| Name | Fields besides `id` |
|---|---|
| `goto` | `az`, `el` in degrees, at least one |
| `nudge` | `axis` `"az"` or `"el"`, `direction` `"cw"`, `"ccw"`, `"up"`, `"down"` |
| `stop` | none |
| `lnb` | `volts` 0, 13, 14 or 18; `tone` true or false (default false) |
| `tune` | `mhz`, `sr`, `std` (2, 3, 6), `pol` (0-3) |
| `scan/start` | any of `mode`, `az_min`, `az_max`, `el_min`, `el_max`, `el_step`, `az_step`, `settle_s`, `samples`; the rest comes from the configuration |
| `scan/pause` | none |
| `scan/resume` | `scan`: the scan id |
| `scan/cancel` | none |
| `config` | `changes`: an object of key and value |

The satellite lock and tracking are not available over MQTT; use the web console, the command line
or the [HTTP API](api.md).

Success is `{"ok": true, ...}`: `goto` adds the degrees sent, `stop` adds `held`,
`unconfirmed` and `message` (show the message), `scan/start` adds `scan`. `goto`
answers when the move is under way, not when the dish has arrived.

Failure is `{"ok": false, "error": code, "message": text}`. Codes: `invalid`,
`forbidden`, `unknown_command`, `unavailable`, `busy`, `out_of_limits`, `fault`,
`stopped`, `lease_ended`, `locked`, `unreachable`, `link_down`, `timeout`,
`protocol`, `internal`.

Rules:

- Retained command messages are ignored. Do not publish commands with `-r`.
- `stop` is carried out whatever its payload, ahead of everything that waits. At
  most four other commands run at once; more are answered with `busy`.
- A stop over MQTT depends on the network and the broker. It is not a safety stop.
- `config` changes only `limits.`, `motion.`, `telemetry.`, `site.`, `orientation.`,
  `scan.`, `satscan.` and `display.` keys. Everything else, such as `serial.`, `access.`,
  `mqtt.`, `power.` and all secrets, is refused.
- Raw console commands and the service unlock are not available over MQTT.

## Examples

    mosquitto_sub -h broker.example -t 'vuqube/#' -v

    mosquitto_pub -h broker.example -t vuqube/cmd/goto -m '{"id":"1","az":120,"el":30}'
    mosquitto_pub -h broker.example -t vuqube/cmd/stop -m '{"id":"2"}'
    mosquitto_pub -h broker.example -t vuqube/cmd/nudge -m '{"id":"3","axis":"az","direction":"cw"}'
    mosquitto_pub -h broker.example -t vuqube/cmd/lnb -m '{"id":"4","volts":18,"tone":false}'
    mosquitto_pub -h broker.example -t vuqube/cmd/scan/start \
        -m '{"id":"5","az_min":60,"az_max":180,"el_min":21,"el_max":41,"el_step":2}'
    mosquitto_pub -h broker.example -t vuqube/cmd/config -m '{"id":"6","changes":{"limits.el_max":40}}'

With TLS and a login add `-p 8883 --capath /etc/ssl/certs -u operator -P '...'`.

## Emergency power off

With `power.method` set to `mqtt`, the emergency stop publishes
`power.off_payload` to `power.off_topic` (used as given, without the prefix) with
QoS 1. It needs `mqtt.enabled` and a connected broker, and counts as failed if
the broker does not confirm within 5 seconds. The confirmation shows that the
broker took the message, not that the switch has acted on it.
