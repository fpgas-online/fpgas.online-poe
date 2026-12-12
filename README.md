# fpgas.online-poe

SNMP PoE switch management for the [fpgas.online](https://fpgas.online) FPGA-as-a-Service platform.

## Overview

Controls Netgear PoE switches to power-cycle Raspberry Pi boards connected to FPGA devices. Provides a Python library, Django web UI, and shell scripts for managing switch ports.

## Features

- SNMP-based PoE port control (on/off/toggle)
- Django views for web-based switch status and control
- CLI tools for scripted port management
- Per-port operations from the web; bulk operations (all on, all off) only from the shell scripts

## Installation

Library only:

```bash
pip install git+https://github.com/fpgas-online/fpgas.online-poe.git
```

With CLI extras:

```bash
pip install "fpgas-online-poe[cli] @ git+https://github.com/fpgas-online/fpgas.online-poe.git"
```

## Configuration

The switch connection is configured via environment variables. There are two
shapes; the first one found wins.

### Per-port-VLAN switches (welland)

The switches are the ones `fpgas-switch-setup` manages, spoken to over SNMP v2c
through `netgear_switch`:

| Variable | Description |
|----------|-------------|
| `FPGAS_SWITCHES_CONFIG` | Path to the `switches:` YAML infra renders (`/etc/fpgas/switches.yml`) |
| `FPGAS_SWITCH_COMMUNITY_<index>` | SNMP write community for switch `<index>` |
| `FPGAS_SWITCH_COMMUNITY` | Fallback community for every switch without its own |

Requests carry `{"port": "42", "switch": 2}`; `switch` may be omitted when only
one switch is configured. Needs the net-snmp CLI tools (apt: `snmp`) on the host.

### Legacy single SNMPv3 switch (PS1)

| Variable | Description |
|----------|-------------|
| `SNMP_SWITCH_HOST` | Switch IP address |
| `SNMP_SWITCH_OID` | SNMP OID for PoE control |
| `SNMP_SWITCH_USERNAME` | SNMPv3 username |
| `SNMP_SWITCH_SECURITY_LEVEL` | SNMPv3 security level |
| `SNMP_SWITCH_AUTH_PROTOCOL` | Authentication protocol |
| `SNMP_SWITCH_AUTHKEY` | Authentication key |
| `SNMP_SWITCH_PRIV_PROTOCOL` | Privacy protocol |
| `SNMP_SWITCH_PRIVKEY` | Privacy key |

`SNMP_SWITCH_AUTH_PROTOCOL` is one of `NoAuth`, `MD5`, `SHA` (SHA-1), `SHA224`, `SHA256`, `SHA384`, `SHA512`;
`SNMP_SWITCH_PRIV_PROTOCOL` one of `NoPriv`, `DES`, `3DES`, `AES` (AES-128), `AES128`, `AES192`, `AES192BLMT`,
`AES256`, `AES256BLMT`. Any other value, or a missing host, username, OID or key the protocol needs, is a
configuration error (503) that names the variable. `python -m snmp_switch.utils PORT [1|2]` (what `scripts/poe.sh`
runs) prints the reason on stderr and exits 1 when the switch does not answer; `--test` prints the settings with the
keys hidden.

These are set by the [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) Ansible `snmp` role via `/etc/environment`.

### Which requests the Django views act on

`/snmp/status`, `/snmp/toggle`, `/snmp/power` and `/snmp/link` take a JSON body `{"port": ..., "switch": ...}` by
POST and need no login, so the Django project that routes them must say which ports
they may touch. Until it does, every request is refused (503): the package is never
an open endpoint by default.

| Django setting | Purpose |
|----------------|---------|
| `SNMP_SWITCH_PORT_POLICY` | Dotted path of a callable `policy(request, switch, port) -> bool`: whether that port is a board the site offers. `switch` is the switch's index (None on the legacy single switch), `port` an int. Answer it from the data the site's pages are built from, not from a list. Required. |
| `SNMP_SWITCH_RATE_LIMIT_CACHE` | Alias in `CACHES` of the store that holds a port after each switch. It must be shared by every process serving the views (redis, memcached, the database), not per-process memory. Required for `/snmp/toggle` and `/snmp/power`. |
| `SNMP_SWITCH_ON_AFTER_OFF` | Seconds a port is held after it was switched off, before it may be switched (on) again. Optional, default 10. |
| `SNMP_SWITCH_OFF_AFTER_ON` | Seconds a port is held after it was switched on or power-cycled (a cycle ends on), before it may be switched (off, or cycled) again. Optional, default 60. |

The wait depends on what was done last, and there is no other limit (Tim, 17 Oct 2026: "The time delay between power off to power on should be ~10 seconds. The time delay from power on -> power off should be ~60 seconds."). The single interval that came before, `SNMP_SWITCH_TOGGLE_INTERVAL`, is refused by name (503) so that a site still setting it hears about it.

What a request gets:

| Answer | When |
|--------|------|
| 200 | The port is a board the site offers (and, for `toggle` and `power`, is not held by the last switch of it). |
| 400 | The body is not JSON, or the port or switch is not a whole number in range, or the switch is not configured. |
| 403 | The port is not one of the switch's access ports, or is one the switches file gives another job (gateway trunk, downstream trunk, uplink): refused before the policy is asked, so no registration, wrong or forged, can reach it. Or the policy says the port is not a board the site offers. Nothing is sent to the switch. |
| 429 | `toggle` or `power` of a port still held by its last switch, with a `Retry-After` header (seconds left). Nothing is sent to the switch. |
| 502 | The switch did not answer, answered with an error or with something that is neither on nor off (the legacy switch), or does not list the port as a PoE port. The error is a fixed text; the switch library's own text, which can name the switch's address, is only logged. For `toggle`: "on" is tried again a few times after "off"; if the port may still be off, or the power cycle did not happen (the switch did not take the "off": "on" is still sent, and nothing was reset) or is not certain (no answer to the "off"), the rate-limit claim is given back so that it can be tried again at once, and the error says so. |
| 503 | No policy, no rate-limit store (or it is not answering), or no switch configured (or not fully: a switch's community, a legacy `SNMP_SWITCH_*` variable; the error names the variable, never its value). This is worked out before the port is claimed, so a 503 for configuration holds nothing, for `toggle`, `power` and `link` alike. |

Every error is JSON `{"error": "<reason>"}`.

`/snmp/power` takes `{"port": ..., "switch": ..., "on": true|false}` (`on` must be a JSON boolean, else 400) and sets that port on or off, with no cycle. It answers `{"state": "on"|"off", "next_in": <seconds>}`, `next_in` being how long the port is now held (the page counts it down); when the switch reads back the other state (it did not take the request) the port is not held and `next_in` is 0. It is guarded exactly like `toggle` and shares its per-port hold (a `toggle` and a `power` of one port count against each other). Every request that reaches the switch, or is turned away by the limit, logs one INFO line through `snmp_switch.views`: `poe <on|off> switch=S port=P from=<client address> ua=<user agent> result=<state, error ... or rate-limited Ns>`. The client address is nginx's `X-Real-IP` (the peer it saw), else `REMOTE_ADDR`; the user agent is cut to 200 characters with control characters removed.

`/snmp/link` takes `{"port": ..., "switch": ..., "enabled": true|false}` and enables or disables that port at the switch (IF-MIB `ifAdminStatus`): the switch dashboard's link badge (Tim, 17 Oct 2026: "Clicking the badge should turn the link on / off"). It answers `{"link": "enabled"|"disabled", "next_in": <seconds>}`, the state read back from the switch. It has the same guards as `power` (an access port only: never a trunk or uplink, refused before the policy is asked; the site's policy; same-origin JSON) and the same holds, kept apart from the power's (a port's link and its PoE do not wait on each other). A write the switch does not read back is a 502 and holds nothing. The legacy single switch has no link control (503). Each request logs one INFO line `link <enable|disable> switch=S port=P from=... ua=... result=...`, and the board's page is told `snmp: set link <state>`. The dashboard's reading carries each port's `admin_enabled`.

The site's own code power cycles a port with `snmp_switch.views.cycle_port(switch, port, why)`, which has no request and so does not ask the site's policy. It has the bound, the hold and the failures of `toggle`, as exceptions; `why` is logged and shown in the board page's status log.

The access-port bound needs the switches file, so it exists on the per-port-VLAN scheme only. The legacy single switch has no description of its ports: there the policy alone decides. The switches file has no notion of a service port: one inside the access range is treated like any other access port (accepted only if the policy offers it).

### What the board page is told, and the port's lease

`toggle` and `power` send one line, `snmp: set power <state>` (`link`: `snmp: set link <state>`; a `toggle` with a
reason first sends `snmp: power cycle: <why>`), to the status log of the board's page, once the switch is done, so
that nothing but the switch comes between the "off" and the "on". A line that cannot be sent (no channel layer, one
that fails or does not answer in 2 seconds) is logged and changes nothing else. Channel
group `pistat_<the Pi's hostname>` (`pistat_pi-sw2-p46`) on the per-port-VLAN switches, `pistat_pi<port>` on the
legacy single switch. `status` sends nothing; the page shows its own answer.

On the per-port-VLAN switches, a board that loses power loses its DHCP lease: after a `toggle` (once "on" is
confirmed) and after a `power` to off, the view starts the gateway's `fpgas-release-port-lease` (installed by
fpgas.online-infra's `pxe` role) for the port, through sudo, in the background. Off unless the site sets
`SNMP_SWITCH_LEASE_RELEASE = True` (`snmp_switch/release.py`).

## The switch poller

`manage.py switch_poller` (the site's Django project; a systemd service on the gateway) watches every board port
of the per-port-VLAN switches (`snmp_switch/poller.py`):

- Every `SWITCH_POLL_SECONDS` (default 2) it reads, per switch, `sysUpTime` plus each board port's `ifOperStatus`
  and `ifLastChange` in one SNMP GET. A port is down only when its `ifOperStatus` is 2 on a read where every
  port answered; a switch that does not answer whole leaves its ports as they were.
- A port's link change (`up`, `down`, or `bounced`: the same state on both reads but a new `ifLastChange`) is
  published as JSON `{"schema": 1, "switch", "port", "hostname", "link", "at"}` on MQTT topic
  `fpgas/<SWITCH_POLLER_SITE>/gw/port` (the broker in `FLEET_MQTT`). The site turns it into the board page's
  status line, the switch dashboard's update and the registry's record.
- A port that goes down has its leases released at once; one that bounced, the leases granted before the last reading before the bounce. On every poll, a port read down twice in a row
  that still holds a lease granted before it went down has that lease released. Each release is one line in the
  gateway's journal (`fpgas-lease-release`); a failing port is tried again after 1, 2, 4 ... polls.
- For each check it reads the gateway's `/etc/dnsmasq.d/ports.conf` (each port's addresses and lease time; strictly)
  and dnsmasq's lease file (only each lease's address and expiry) (`snmp_switch/gateway.py`). A lease that runs
  longer than the current lease time was granted under an earlier one, so it counts as granted before the port
  went down.
- It runs `Type=notify` with a watchdog: one `WATCHDOG=1` per complete poll and before each release, and a
  summary line in the journal every 300 polls. It connects to the broker in the background and keeps reconnecting.
- A change is a port's reading differing from its last known one: a reading that is neither up nor down leaves the
  known state. After a switch reboot, or when the poller starts, the first reading is a baseline and reports nothing.

| Django setting | Purpose |
|----------------|---------|
| `SWITCH_POLLER_SITE` | The site's name in the MQTT topic (`welland`). Required. |
| `FLEET_MQTT` | `{"host": ..., "port": ...}`: the broker. Required. |
| `SWITCH_POLL_SECONDS` | The poll period. Optional, default 2. |
| `SNMP_SWITCH_LEASE_RELEASE` | Whether releases run. Optional, default off. |

## Directory Structure

```
src/snmp_switch/    Python library and Django app (views, urls, utils)
scripts/            Shell scripts for PoE control (poe.sh, allpoe.sh)
nginx/              nginx location config for the web UI
pyproject.toml      Package configuration (hatchling build)
```

## fpgas-switch-setup

Converges a Netgear PoE switch's VLAN config (VLAN-per-port isolation for the
FPGA network) to the desired state derived from a YAML `switches:` config —
the same schema as the infra repo's host_vars `switches:` list (keys:
`index, model, mgmt_host, access_ports, gateway_trunk_port,
downstream_trunk_ports, house_uplink_port`).

```
fpgas-switch-setup --config FILE --switch N [--apply] [--community STR] [--host HOST]
```

- `--config FILE` -- path to the YAML config (required)
- `--switch N` -- the `index` of the switch to converge, from `switches:` (required)
- `--apply` -- execute the pending actions; omitted (check mode) only reports them
- `--community STR` -- SNMP community (read and write); defaults to env `FPGAS_SWITCH_COMMUNITY`
- `--host HOST` -- override the config's `mgmt_host` for this run

Check mode (the default) prints each pending action and never writes to the
switch. Only VLANs 2101-2348 and the owned ports' VLAN 1 membership are ever
touched.

**Exit codes:**

| Code | Meaning |
|------|---------|
| `0` | In sync (check mode, nothing pending) or applied cleanly |
| `2` | Drift found in check mode (nothing was written) -- pairs with Ansible's `changed_when: rc == 2` |
| `1` | Error (bad config, missing community, etc.) |

Example, against a local `ngsw serve` mock:

```bash
ngsw serve --model gsm7252ps --port 1610 &
FPGAS_SWITCH_COMMUNITY=public fpgas-switch-setup \
  --config switches.yml --switch 2 --host 127.0.0.1:1610
```

## Linting

- **ruff**: blocking
- **shellcheck**: blocking

## Related Repos

- [fpgas.online-site](https://github.com/fpgas-online/fpgas.online-site) -- Django web app (depends on this package)
- [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) -- Ansible deployment and SNMP config

## License

Apache 2.0
