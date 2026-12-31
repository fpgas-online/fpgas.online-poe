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

The `[cli]` extra is empty today: both command-line tools, `fpgas-switch-setup` and `fpgas-fleet-watchdog`, come with
the base install (`pyproject.toml`: `[project.scripts]`, and `[project.optional-dependencies]` for the extra).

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

These are set by the [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) Ansible `site` role (its `snmp.yml` tasks) via `/etc/environment`.

### Which requests the Django views act on

`/snmp/status`, `/snmp/toggle`, `/snmp/power` and `/snmp/link` take a JSON body `{"port": ..., "switch": ...}` by
POST and need no login, so the Django project that routes them must say which ports
they may touch. Until it does, every request is refused (503): the package is never
an open endpoint by default.

| Django setting | Purpose |
|----------------|---------|
| `SNMP_SWITCH_PORT_POLICY` | Dotted path of a callable `policy(request, switch, port) -> bool`: whether that port is a board the site offers. `switch` is the switch's index (None on the legacy single switch), `port` an int. Answer it from the data the site's pages are built from, not from a list. Required. |
| `SNMP_SWITCH_RATE_LIMIT_CACHE` | Alias in `CACHES` of the store that holds a port after each switch. It must be shared by every process serving the views (redis, memcached, the database), not per-process memory. Required for `/snmp/toggle`, `/snmp/power` and `/snmp/link`. |
| `SNMP_SWITCH_ON_AFTER_OFF` | Seconds a port is held after it was switched off, before it may be switched (on) again. Optional, default 10. |
| `SNMP_SWITCH_OFF_AFTER_ON` | Seconds a port is held after it was switched on or power-cycled (a cycle ends on), before it may be switched (off, or cycled) again. Optional, default 60. |
| `SNMP_SWITCH_OWED_ON_FINISHER` | `True` on a host whose switch poller finishes the on a power cycle owes (see "The on a power cycle owes its port"); fpgas.online-infra sets it where the poller runs. Then a power cycle holds the power off for `SNMP_SWITCH_ON_AFTER_OFF` instead of half a second, its hold lasts that off plus `SNMP_SWITCH_OFF_AFTER_ON`, and `toggle` answers once the off is confirmed and leaves the on to a thread (below). Optional, default `False`; anything but `True` or `False` refuses `toggle`, `power`, `link` and `cycle_port` (503; `status` still answers). |

The wait depends on what was done last, and there is no other limit (Tim, 17 Oct 2026: "The time delay between power off to power on should be ~10 seconds. The time delay from power on -> power off should be ~60 seconds."). The single interval that came before, `SNMP_SWITCH_TOGGLE_INTERVAL`, is refused by name (503) so that a site still setting it hears about it.

What a request gets:

| Answer | When |
|--------|------|
| 200 | The port is a board the site offers (and, for `toggle` and `power`, is not held by the last switch of it). |
| 400 | The body is not JSON, or the port or switch is not a whole number in range, or the switch is not configured. |
| 403 | The port is not one of the switch's access ports, or is one the switches file gives another job (gateway trunk, downstream trunk, uplink): refused before the policy is asked, so no registration, wrong or forged, can reach it. Or the policy says the port is not a board the site offers. Or the request's Content-Type is not `application/json`, or the request comes from another site's page. Nothing is sent to the switch. |
| 429 | `toggle`, `power` or `link` of a port still held by its last switch (`"reason": "held"`, `Retry-After` the seconds left), or, for `toggle` and `power`, a port being switched at this moment by a power cycle, a `power` or the switch poller (`"reason": "locked"`, `Retry-After: 5`). Nothing is sent to the switch. |
| 502 | The switch did not answer, answered with an error or with something that is neither on nor off (the legacy switch), or does not list the port as a PoE port. The error is a fixed text; the switch library's own text, which can name the switch's address, is only logged. For `toggle`: "on" is tried again a few times after "off"; if the port may still be off, or the power cycle did not happen (the switch did not take the "off": "on" is still sent, and nothing was reset) or is not certain (no answer to the "off"), the rate-limit claim is given back so that it can be tried again at once, and the error says so. |
| 503 | No policy, no rate-limit store (or it is not answering), or no switch configured (or not fully: a switch's community, a legacy `SNMP_SWITCH_*` variable; the error names the variable, never its value). This is worked out before the port is claimed, so a 503 for configuration holds nothing, for `toggle`, `power` and `link` alike. |

Every error in the table is JSON `{"error": "<reason>"}`; a 429's also has `"reason"`. A request that is not a POST gets
the framework's own 405 (Django's `require_POST`), outside these JSON answers.

`/snmp/power` takes `{"port": ..., "switch": ..., "on": true|false}` (`on` must be a JSON boolean, else 400) and sets that port on or off, with no cycle. It answers `{"state": "on"|"off", "next_in": <seconds>, "at": <time>}`, `next_in` being how long the port is now held (the page counts it down) and `at` the time the switch had been written and read back (ISO 8601, with the offset); when the switch reads back the other state (it did not take the request) the port is not held and `next_in` is 0. It is guarded exactly like `toggle` and shares its per-port hold (a `toggle` and a `power` of one port count against each other). Every request that reaches the switch, or is turned away by the limit, logs one INFO line through `snmp_switch.views`: `poe <on|off> switch=S port=P from=<client address> ua=<user agent> result=<state, error ... or rate-limited Ns>`. The client address is nginx's `X-Real-IP` (the peer it saw), else `REMOTE_ADDR`; the user agent is cut to 200 characters with control characters removed.

`/snmp/link` takes `{"port": ..., "switch": ..., "enabled": true|false}` and enables or disables that port at the switch (IF-MIB `ifAdminStatus`): the switch dashboard's link badge (Tim, 17 Oct 2026: "Clicking the badge should turn the link on / off"). It answers `{"link": "enabled"|"disabled", "next_in": <seconds>, "at": <time>}`, the state read back from the switch, `at` as for `power`. It has the same guards as `power` (an access port only: never a trunk or uplink, refused before the policy is asked; the site's policy; same-origin JSON) and the same holds, kept apart from the power's (a port's link and its PoE do not wait on each other). A write the switch does not read back is a 502 and holds nothing. The legacy single switch has no link control (503). Each request logs one INFO line `link <enable|disable> switch=S port=P from=... ua=... result=...`, and the board's page is told `snmp: set link <state>`. The dashboard's reading carries each port's `admin_enabled`.

The site's own code power cycles a port with `snmp_switch.views.cycle_port(switch, port, why)`, which has no request and so does not ask the site's policy. It has the bound, the hold and the failures of `toggle`, as exceptions; `why` is logged and shown in the board page's status log.

The access-port bound needs the switches file, so it exists on the per-port-VLAN scheme only. The legacy single switch has no description of its ports: there the policy alone decides. The switches file has no notion of a service port: one inside the access range is treated like any other access port (accepted only if the policy offers it).

### What the board page is told, and the port's lease

`power` sends one line, `snmp: set power <state>`, and `toggle` two, one for the "off" and one for the "on"
(`snmp: set power on, by the Reset`); `link` sends `snmp: set link <state>`, and a `toggle` with a reason first sends
`snmp: power cycle: <why>`. They go to the status log of the board's page, once the switch is done, so
that nothing but the switch comes between the "off" and the "on". A line that cannot be sent (no channel layer, one
that fails or does not answer in 2 seconds) is logged and changes nothing else. Channel
group `pistat_<the Pi's hostname>` (`pistat_pi-sw2-p46`) on the per-port-VLAN switches, `pistat_pi<port>` on the
legacy single switch. `status` sends nothing; the page shows its own answer.

On the per-port-VLAN switches, a board that loses power loses its DHCP lease: after a `toggle` whose "off" the switch
confirmed (whatever its "on" answered; when the switch poller is to send the "on", right after the "off") and after a
`power` to off, the view starts the gateway's `fpgas-release-port-lease` (installed by
fpgas.online-infra's `pxe` role) for the port, through sudo, in the background. Off unless the site sets
`SNMP_SWITCH_LEASE_RELEASE = True` (`snmp_switch/release.py`). Its outcome is only logged: a warning when the
leases were released but a record of the release was not published (the script's exit 3), an error when it failed.

A release comes to one of three outcomes (`release.Released`), from the script's exit status: `RELEASED` (exit 0:
released, logged and published, or nothing to release), `RELEASED_UNPUBLISHED` (exit 3, fpgas.online-infra PR 450:
the leases are gone, a record did not reach the broker), and `FAILED` (any other exit, or the script did not run or
did not finish in 75 seconds). `release.release_port_lease` waits for the script and returns it with the script's
words (`release.Release`).

### What a board page can state of a power cycle

Every on line says who switched the port on (fpgas.online-site issue 305):

| Who | Where the poller finishes owed ons | Elsewhere |
|---|---|---|
| A Reset's own on | `snmp: set power on at HH:MM:SS UTC, by the Reset` | `snmp: set power on, by the Reset` |
| The site's power cycle (`cycle_port`) | `snmp: set power on at HH:MM:SS UTC, by the site's power cycle (<why>)` | `snmp: set power on, by the site's power cycle (<why>)` |
| The switch poller | `snmp: set power on at HH:MM:SS UTC, by the switch poller: the power cycle's own on did not come` | |
| By hand (`leave_off.switch_on`) | `snmp: set power on at HH:MM:SS UTC, by hand (<why>)` | |

An on the switch did not confirm gets `snmp: the switch did not confirm switching the power back on at HH:MM:SS UTC;
the switch poller tries again`, or, where no poller finishes owed ons, `snmp: the switch did not confirm switching the
power back on`.

The messages of a cycle's lines (a Reset, `cycle_port`, the poller, `leave_off`) also carry what happened to the power
as data, in one key, `power` (issue 304). Times are seconds since the epoch, taken when the switch answered:

- the off: `{"event": "off", "at": <time>, "due": <time>}`, with `due` only where an on is owed at a time (the poller
  finishes owed ons);
- an on: `{"event": "on", "at": <time>, "by": "reset" | "cycle" | "poller" | "hand"}`;
- an on the switch did not confirm: `{"event": "on-failed", "at": <time>}`.

There is no new `status`: the pages act on `status`. The other lines (`snmp: power cycle: <why>`, a `power` request's,
`link`'s) carry no `power`.

After the on, the cycle is kept for 15 minutes (`owed.KEEP_FINISHED`, issue 303), in the same store, so a page loaded
later can say when the power came back and who switched it on. `owed.last_cycle(ref)` gives `{"off_at", "on_at", "by",
"why", "id"}`, or `None`:

- `off_at` is the off the switch confirmed. The owed record notes it there (`off_at`, also in `leave_off.owed_on`).
  It is `None` for a cycle whose off was never confirmed, for example one whose process died before the switch
  answered and which the poller finished;
- it is written only once the switch confirmed the on: by the Reset's thread, by a cycle in its request, by the poller,
  or by `leave_off.switch_on` for the cycle it finishes. An on the switch did not confirm, a port the poller found on,
  and a cut the switch refused keep nothing;
- it is removed by the next cycle's owed record (before it is written: a cycle whose store cannot remove it is refused,
  as one whose record cannot be written), by every `power` request that gets past the port's hold and lock, whatever
  the switch then answers (a person decided the port's power since), by a `switch_on` with no owed on, and by running
  out;
- a cycle whose off the switch did not answer but whose on it confirmed is kept with `off_at` `None`: the power may
  have been cut, and it was switched on.

`owed.owed(ref)` and `owed.last_cycle(ref)` take a `PortRef` (`snmp_switch.switches.requested_port({"port": p,
"switch": s})`) and raise `PoeConfigError` when the store does not answer. A kept cycle that cannot be written after
a confirmed on, or removed by a `power` request or a `switch_on`, is logged: a page then says nothing of that on, or
names an on that did happen. A new cycle that cannot remove it is refused (above).

The fleet watchdog's own power cycles (`fpgas-fleet-watchdog`) are not poe's: they write no owed record and no kept
cycle, and send no line with `power`. A page shows nothing of them. Nor do they remove a kept cycle, and neither does
a cut made outside poe (the switch's own interface): `last_cycle` is the last poe cycle that ended within
`KEEP_FINISHED`, not the last time the port's power came back.

### The on a power cycle owes its port

A `toggle` or `cycle_port` switches the port off and then on. Before the off it writes, in the store of the ports'
holds (`SNMP_SWITCH_RATE_LIMIT_CACHE`), a record of the on it owes the port. It holds a per-port lock from before the
off until its on is done: 90 seconds, renewed before each switch, and given back only by its holder. Once the switch
confirms the on, the record is removed; if the on is not confirmed, the record stays. A store that cannot take the
record refuses the cycle (503) before anything is sent.

A `power` request takes the same lock while it switches. Before an off, it removes the port's record, so a
person's off is never undone, even one the switch carried out without answering. After an on, the record is removed
only once the switch confirmed the on; a failed on keeps it, and the poller switches the port on. When the lock is
held, `toggle` and `power` answer 429 ("is being switched at this moment"), with `Retry-After: 5`, and send nothing.

Where `SNMP_SWITCH_OWED_ON_FINISHER` is `True`, a `toggle` sends the off, and once the switch confirms it answers
`{"<port>": ["off", "pending"]}`. The off lasts `SNMP_SWITCH_ON_AFTER_OFF` from the switch's answer, however long that
took: the record is moved to that time. It gives the lock back and leaves the on to a thread of the same process, one the
interpreter waits for, so a gentle restart still switches the port on. At the record's time the thread takes the lock
again and switches the port on, but only if the record is still this cycle's own: a `power` since (which needs the
port's hold cleared first) or the switch poller has decided otherwise. The board page gets
`snmp: set power off at HH:MM:SS UTC; on due at HH:MM:SS UTC` after the off, then `snmp: set power on at HH:MM:SS UTC, by the Reset`, or, if
the switch does not confirm the on, `snmp: the switch did not confirm switching the power back on at HH:MM:SS UTC; the
switch poller tries again`. The hold is then given back and the record stays for the poller. An off the switch did
not take is answered at once, as before (the on is sent in the request, and a 502 says what is known).
`cycle_port` stays in its call: the same longer off and timed lines, with `["off", "on"]` once it is done. Its on
line says `by the site's power cycle (<why>)`.

If the process running the cycle dies between the off and the on, the switch poller (below) switches the port on
(`snmp_switch/owed.py`), through clients with its own 2-second timeout and no retry:

- It acts on a record 15 seconds after the record's time.
- It reads the port first: a port that is already on only loses its record.
- A port it could not read or switch on is tried again on the next poll; a record it cannot use is logged and holds
  up no other port.
- 15 minutes after the record's time (the site's own bound for a board to come back after a restart), a port that is
  not on is left as it is, with an error in the journal and the board page line `snmp: the port may still be off: a
  power cycle's own on never came; press Reset`.
- A port it switches on gets the line `snmp: set power on at HH:MM:SS UTC, by the switch poller: the power cycle's own on
  did not come`.

The poller can't tell one case apart: a person who switches a port off outside poe (the switch's own pages, an SNMP
tool) less than 15 minutes after a cycle that died. That port is switched on again. This is an accepted limit.
The fleet watchdog's own power cycle writes no record. If it cuts a port that still holds a dead cycle's record, the
poller may switch that port on before the watchdog does, which only makes the watchdog's off shorter.

After each poll whose owed ons it checked, the poller writes the time and the ports it covered in the same store.
`owed.poller_alive(max_age, ref=None)` says whether that happened within the last `max_age` seconds, and, given a
port, whether the poll covered it: whether an on that port is owed now would be switched on. The poller reads the
switches file once, when it starts, so a port the file gained since then is not covered.

#### Proving the poller on a live gateway

`snmp_switch/leave_off.py` is a test tool for the poller. It does a power cycle's first half alone. It is for a
port that no visitor can be using. It has no command here: the site's own command checks who is on the port (the
machine there carries the label it was given, is not offered, has no boards and is not held), then calls it.

- `leave_off(switch, port, why, poller_max_age=10)` takes the port's claim and lock, writes the record and sends the
  off. It then gives the lock and the claim back and returns `{"ref", "off_at", "due", "id", "by"}`. The on is due
  at the switch's answer plus what a Reset's off lasts on that host (half a second, or `SNMP_SWITCH_ON_AFTER_OFF`
  where `SNMP_SWITCH_OWED_ON_FINISHER` is `True`). The poller switches the port on 15 seconds after that. The board
  page gets `snmp: set power off at HH:MM:SS UTC; on due at HH:MM:SS UTC, from the switch poller (<why>)`.
  Then it releases the port's leases as a Reset does (cause `power-cycle`), and waits for the release script to
  finish, at most 75 seconds, before it returns. It runs in a command, whose process ends when it returns: a
  release left running in the background would end with it (a transient systemd unit stops its whole cgroup), the
  lease gone but neither logged nor published. `leave_off.ReleaseFailed` says the port is off and owes its on (with
  when the poller switches it on), but the release did not finish (the script exited 1 or 2, its words follow; it
  did not finish in time; or it did not run), or that the lease is released but the record of the release was not
  published (the script's exit 3), so the site will not count this as a power cut.
- `switch_on(switch, port, why)` is the way back by hand. It switches the port on, as `power` does: under its claim,
  which it keeps for the hold after an on, and its lock. It removes the record once the switch confirms. It works
  with no poller and no record. The board page gets `snmp: set power on at HH:MM:SS UTC, by hand (<why>)`.
  It refuses neither on purpose: it is the way back for exactly the case where the poller did not come. For the same
  reason `leave_off` gives its claim back: the hold after an on must not keep `switch_on` waiting.
- `owed_on(switch, port)` reads the port's record (`{"due", "by", "id", "off_at"}`, or nothing) and sends nothing to the
  switch.

`leave_off` and `switch_on` refuse, and send nothing, for the cases below (`owed_on` too, for the first two):
- no switch named (`leave_off.Refused`), or a switch index where the legacy single switch is configured
  (`PoeRequestError`: it has no index, and no poller);
- a port that is not an access port (`PoeNotABoardPort`);
- a port whose hold has not run out;
- a port whose lock is taken.

The last two raise `leave_off.Refused`.

`leave_off` also refuses (`leave_off.Refused`) a port that already owes an on, a poller that has not finished a
poll of that port within `poller_max_age` seconds, and a host that does not release leases
(`SNMP_SWITCH_LEASE_RELEASE`): the lease would stay, and no record of its release would be published. Its user needs
that setting, the gateway's release script and the sudoers rule that lets it run that script (fpgas.online-infra's
`pxe` role, `/etc/sudoers.d/fpgas-lease-release`, for the site's account). `leave_off.SwitchFailed` says the switch did not confirm. The record then stays, and the
poller reads the port and switches it on or removes the record.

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
  gateway's journal (`fpgas-lease-release`); a failing port is tried again after 1, 2, 4 ... polls. A release
  whose record was not published (the script's exit 3) is a release, not a failure: the leases are gone. It is
  one warning with the script's words, and no backoff; the poller's periodic `polls:` log line counts these
  releases apart (`unpublished`).
- For each check it reads the gateway's `/etc/dnsmasq.d/ports.conf` (each port's addresses and lease time; strictly)
  and dnsmasq's lease file (only each lease's address and expiry) (`snmp_switch/gateway.py`). A lease that runs
  longer than the current lease time was granted under an earlier one, so it counts as granted before the port
  went down.
- After each poll it switches on the ports that power cycles left off (see "The on a power cycle owes its port"
  above); a failure there is logged and the polling goes on. Nothing else is written to a switch.
- It runs `Type=notify` with a watchdog: one `WATCHDOG=1` per finished poll and before each release, and a
  summary line in the journal every 300 polls. A poll that read no switch at all still counts as finished, so the
  watchdog does not show a switch outage or a broker outage; the journal does (next two points). It connects to the
  broker in the background, logged in, and keeps reconnecting; a broker that refuses the login ends the process
  (systemd starts it again), since trying again does not help.
- A switch that does not give a complete reading is logged when it starts, again every 5 minutes
  (`OUTAGE_LOG_SECONDS`) with how long it has lasted (a monotonic clock) and the reason (the exception type, and its
  text for the poller's own `PollError` and the library's `SnmpError`; any other exception gives its type only; a
  timeout says that a switch that is down and a wrong community look the same), and once with its length when it
  answers again. When no switch was read in a poll, the same rhythm is logged as an error.
- The MQTT link logs connect, failed connect and disconnect with the reason, and the same 5-minute rhythm while the
  broker is away. A record published while it is away is logged as queued with the number waiting (they wait in
  paho's memory and are lost if the service restarts), not as sent. Only failed connects are limited to one line per
  interval; a link that connects and drops again writes a line each time.
- A change is stored as reported only after its publish returned: if `publish` raises, the next poll reports it
  again (and the changes before it are not repeated). `run()` still ends the process when `publish` raises (systemd
  restarts it), and a restart takes the present state as the baseline, so that change is lost.
- A change is a port's reading differing from its last known one: a reading that is neither up nor down leaves the
  known state. After a switch reboot, or when the poller starts, the first reading is a baseline and reports nothing.

| Django setting | Purpose |
|----------------|---------|
| `SWITCH_POLLER_SITE` | The site's name in the MQTT topic (`welland`). Required. |
| `FLEET_MQTT` | `{"host": ..., "port": ..., "username": ..., "password": ...}`: the broker, and the gateway services' login on it, written by fpgas.online-infra. Required: the broker drops an anonymous client's port records, so without the login the poller does not start, and a refused login ends it. |
| `SWITCH_POLL_SECONDS` | The poll period. Optional, default 2. |
| `SNMP_SWITCH_LEASE_RELEASE` | Whether releases run. Optional, default off. |

## Directory Structure

```
src/snmp_switch/    Python library and Django app (views, urls, utils)
src/switch_setup/   fpgas-switch-setup: converges a switch's VLAN config
src/fleet_watchdog/ fpgas-fleet-watchdog: restarts boards that do not work
scripts/            Shell scripts for PoE control (poe.sh, allpoe.sh)
                    allpoeoff.sh: switches the power of every port off
                    vlan_capacity_probe.py: a Python script that probes how many VLANs a switch accepts
nginx/              nginx location config for the web UI
tests/              the tests (pytest)
.github/workflows/  CI: build and release the package; tests, ruff and shellcheck
pyproject.toml      Package configuration (hatchling build)
uv.lock             locked dependencies
ruff.toml           ruff settings
CLAUDE.md           notes for coding agents
```

## fpgas-switch-setup

Converges a Netgear PoE switch's VLAN config (VLAN-per-port isolation for the
FPGA network) to the desired state derived from a YAML `switches:` config —
the same schema as the infra repo's host_vars `switches:` list (keys:
`index, model, mgmt_host, access_ports, gateway_trunk_port,
downstream_trunk_ports, house_uplink_port`, and `management_vlan`, the VLAN the
switch is managed in: board ports leave it last, and without the key the tool
refuses to take them out of any VLAN outside 2101-2348).

```
fpgas-switch-setup --config FILE --switch N [--apply] [--community STR] [--host HOST]
```

- `--config FILE` -- path to the YAML config (required)
- `--switch N` -- the `index` of the switch to converge, from `switches:` (required)
- `--apply` -- execute the pending actions; omitted (check mode) only reports them
- `--community STR` -- SNMP community (read and write); defaults to env `FPGAS_SWITCH_COMMUNITY`
- `--host HOST` -- override the config's `mgmt_host` for this run

Check mode (the default) prints each pending action and never writes to the
switch. VLANs are created and deleted only in 2101-2348. A board (access) port
is made an untagged member of its own VLAN and removed from every other VLAN,
whatever its ID, tagged or untagged. A trunk or uplink port inside the
`access_ports` range is refused before the switch is contacted, and so is a
file that gives one port two of the jobs `gateway_trunk_port`,
`house_uplink_port` and `downstream_trunk_ports`, or names a port twice in
`downstream_trunk_ports` (exit code 1; the message names the entry, the port
and its jobs).

`--apply` prints each action once it is done. Removing a board port rewrites the
VLAN's whole port list, so after each membership write the trunk and uplink ports
are compared with what they were; if one changed, the tool tries to put it back,
says whether it did, and stops. A write that answered with an error but took effect does not stop the run.
At the end, and also when there was nothing to do, the board ports are checked in
the live VLAN table too: each must be an untagged member of its own VLAN and of
no other, so a switch that still forwards an old VLAN is not reported as in sync.
A switch that gives no live VLAN table is an error, not a pass.
Nothing is saved to the switch's startup configuration (#27).

**Exit codes:**

| Code | Meaning |
|------|---------|
| `0` | In sync (check mode, nothing pending) or applied cleanly |
| `2` | Drift found in check mode (nothing was written): returned only without `--apply`. fpgas.online-infra's `switch_vlans` role runs the tool with `--apply` and counts a change by output on stdout, not by this code |
| `1` | Error: bad config, missing community, switch not answering, or giving no live VLAN table, when nothing was written, or a write it did not carry out. Actions printed before it are done |
| `3` | The switch is not as planned: a trunk or uplink port changed, it could not be read after a write or at the end, or it still differs at the end. stderr says which |

Example, against a local `ngsw serve` mock:

```bash
ngsw serve --model gsm7252ps --port 1610 &
FPGAS_SWITCH_COMMUNITY=public fpgas-switch-setup \
  --config switches.yml --switch 2 --host 127.0.0.1:1610
```

## fpgas-fleet-watchdog

Restarts boards that do not work, by a power cycle (off, 30 seconds, on) at the switch port. It never restarts a
board that works: putting devices back to their default state is not its job.

### The narrow mode (`mode: link`, the default)

It power-cycles a port only when all of these hold for `fail_threshold` sweeps in a row (2 by default, `interval`
300 seconds apart):

- the switch reports the port's link **down** (ifOperStatus 2). Any other state (testing, unknown, dormant,
  notPresent, lowerLayerDown) or no reading leaves the port unjudged, with a warning every sweep;
- the port's PoE is **delivering**: something draws power. The Pi 3B+ that hang in their boot firmware draw about
  1.9 W with no link;
- nothing answers one **ping** at the port's address within two seconds;
- nobody switched the port's power or its link off;
- this service **saw the port's link up** within `link_seen_window` (24 hours). It is for a board that was up and did
  not come back, such as a Pi that hangs in its boot firmware at a restart. A port that has drawn power with no link
  for longer, or whose link it never saw up, is left to a person; it is named every sweep and never pinged.
  A time ahead of the clock does not count as seen up. A device that never makes a link, such as an Orange Pi waiting in USB FEL mode, is therefore never cut.
  When the link was last seen up is kept in `ports.json`, so it outlives a restart. With no `ports.json` (the first
  start, or the file removed) nothing has been seen up, so nothing is cut until a link has been, and the service
  says so at its start. A `ports.json` it cannot read stops the service, as before.

A visitor reaches a board only over its link, so no visitor can be on a board that this mode cuts. The mode therefore
needs to know nothing about claims or sessions. It logs in nowhere and does not look at the camera, so a board whose link
is up is never cut, whatever runs on it. A port whose link is down and draws no power (an empty socket, a board that is
off) is never cut either.

The limits below apply to it as well: at most `max_recovery_attempts` cycles for each port, given back when its link
is seen up at two sweeps in a row after `boot_grace` (a link that flaps, up at single sweeps, does not give it
back); never a second cycle within `boot_grace`, and no cycle in the first `boot_grace` after a
start (the time of a cycle is not kept across a restart); at most `max_cycles_per_sweep` cycles in one sweep; nothing while
the boards' root is updated, nor for `root_update_hold` after; no cycle in the first sweep after a start. Its own
breaker trips when more than `breaker_fraction` of the powered ports are, at once, ports it would cut (no link, the
link seen up within `link_seen_window`, no answer to a ping, outside `boot_grace`), on all switches or on any
one (and at least `breaker_min_failures`), as a fault of the switch, not of the boards. A ping that cannot be sent at all (a missing
program, no permission) leaves the port unjudged, with a warning every sweep. Right before the cut it looks once
more: the ping first, then the port, so an "off" by a person made meanwhile is obeyed. This mode clears no PoE fault.

`ssh_key` and `known_hosts` are still required in the file, but this mode does not use them.

### The wider rules (`mode: ssh`)

Only where a site sets `mode: ssh`. These rules can cut a board that somebody is using: a board whose ssh server stops
answering, or whose camera sends no video, is cut even though its link is up. Every `interval` seconds the service
looks at every access port that delivers PoE, logs in to the board by ssh, and reads the board's uptime and the state
of its `fpgas-cam.service`.

| What it finds | What it does |
|---------------|--------------|
| A board of ours does not answer | Restarts it after `fail_threshold` sweeps in a row, at most `max_recovery_attempts` times, then gives it up and reports it every sweep |
| The board's ssh server answers, but refuses our login or cannot run our command | Reports it every sweep; never restarts it: it runs |
| A powered port on which our login has never worked, or that was given up | Reports it every sweep; never restarts it |
| The board answers, has a camera and sends no video | Restarts it after `camera_fail_threshold` sweeps in a row, at most `max_camera_cycles` times, then reports it every sweep until video is back |
| No camera, or no camera package | Nothing: healthy |
| The board answers, but the state of its camera cannot be read | Reports an error of its own; never restarts for it |
| The switch reports a PoE fault on the port | Clears it, at most `max_recovery_attempts` times, then reports it every sweep |
| A board of ours gets no power from its port | Reports it every sweep, with what the switch says about the port |
| Somebody switched the port's power or link off | Leaves it off and says so every sweep |
| This service switched the port off and was stopped before it was on again | Switches it on, before anything else |
| The ssh host key is not that of the boards' root | Reports it every sweep; never restarts it: it is another machine, or runs an old root |
| The boards' root is being updated, or was a short time ago | Restarts nothing (see below) |

A port holds a board of ours once the ssh login has worked on it. Nothing else says so: there is no list of boards or
ports to keep. A board that was given up is ours again as soon as the login works.

The service remembers this in `ports.json` in `state_dir`, with the time each board last started, the power cycles and
the attempts to clear a fault used up on each port, and the ports it has switched off and not yet on again. So a restart
of the service gives no power cycle back, and leaves no port off. A missing file is an empty memory. A file it cannot read, understand or write stops the
service. After the first start, a board that is dead already is reported and not restarted: restart it by hand once.

### Updates of the boards' root

An update replaces files under the running boards, and they all refuse our login until they have rebooted, which they do
by themselves, one by one. `nfs_root` is the directory of the root the boards boot from (the one with `etc` in it). In it
the service reads what [nfsroot-watchdog](https://github.com/fpgas-online/nfsroot-watchdog) writes for the boards:

- While there is an update lock, nothing is restarted, no PoE fault is cleared, and failures are not counted. A lock
  older than 24 hours is a stuck update: still no restart, but an error in the journal.
- The same holds for `root_update_hold` seconds (one hour by default) after the update.
- After that, a board that started before the update and has lost its camera was held back on purpose. It is reported
  every sweep and never restarted, like every board that refuses our login. One that does not answer at all is restarted
  as usual.
- A lock or a marker that cannot be read or understood holds everything, with an error in the journal.

### The camera

The camera's state is the unit's: `active` is a working camera, an end with status 78 is no camera, an absent unit is
no camera package, anything else is no video. `active` means that the gateway gets video only with the unit of
[fpgas.online-cam PR 29](https://github.com/fpgas-online/fpgas.online-cam/pull/29), so that has to be in the Pis' root
before this service is switched on.

### Running it

Deployed by the [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra)
`fleet_watchdog` role as the systemd service `fleet-watchdog` on the gateway. Configuration is
`/etc/fpgas/watchdog.yml`, where a key it does not know stops the service (the settings and their defaults are in
`src/fleet_watchdog/config.py`); SNMP write communities come from the environment as
`FPGAS_SWITCH_COMMUNITY_<index>`, the same variables the PoE web views use.

```bash
# one sweep: name the boards that do not work, change nothing
fpgas-fleet-watchdog --config /etc/fpgas/watchdog.yml --once --dry-run --verbose

# run the loop in the foreground
fpgas-fleet-watchdog --config /etc/fpgas/watchdog.yml
```

The dry run writes nothing, and needs no `state_dir` yet. Before the service has ever run, in `mode: link` (the default)
it names each port that draws power with no link as left to a person, and pings none: it has never seen their links up.
In `mode: ssh` it names the boards that do not answer among the ports where the login has never worked. It proposes no
restart: that takes several sweeps. Only a
dry run can go beside the running service; any other second copy stops at once.

A port counts as occupied when it is delivering PoE, whatever the MAC table
says: a board hung hard enough to stop transmitting ages out of the MAC table,
and that is exactly the board worth rescuing.

Safety behaviour worth knowing before running it:

- The first sweep after any start restarts no board. In `mode: ssh` it may clear a PoE fault in that sweep: the clear
  comes before that check, and a port with a fault powers no board.
- If at least `breaker_min_failures` of our boards do not answer, refuse our login or are held on an old root, and they
  are more than `breaker_fraction` of them, it restarts nothing, logs an error, and the sweep counts as failed.
  Most of the fleet failing at once usually means the watchdog is broken, not
  the fleet. The same limits hold for each switch by itself: then nothing on that switch is restarted, and the others
  go on. The counts of failures start again, so that boards which come back one by one afterwards are not restarted.
- One sweep makes at most `max_cycles_per_sweep` power cycles (4 by default), for all reasons together. The journal names
  the boards that wait for the next one.
- Right before it cuts the power it looks once more: a board that answers by now, a port that somebody switched off, or an
  update that has begun ends it.
- The same limits hold for cameras, judged on the boards that have one that was not given up, and so does every camera dark at once where
  there are two or more: that is the stream server. It then restarts no board for its camera, and goes on restarting
  boards that do not answer.
- A board that started less than `boot_grace` seconds ago is not judged on its camera, and one that this service
  restarted is not restarted again in that time.
- When the login works on no port at all, the sweep counts as failed; after `unhealthy_exit_after` of them in a row the
  service exits, so that systemd shows it.
- It leaves a port off that a person switched off, up to the moment it cuts the power and from the moment it has set
  the port on. Two cases remain. An "off" by a person during the 30 seconds in between is undone. And if the
  service was killed, or the switch stopped answering, in the moment between what it did and what it had written down
  (just before its "off", or just after its "on"), one later "off" by a person may be undone once.
- Asked to stop, it finishes the power cycle it is in, up to the "on", and starts no other.
- `exclude` (a switch's index to a list of its ports, empty by default) makes it ignore ports altogether. It is for the
  setup port, where people flash EEPROMs and a power cycle would spoil one. The one thing it still does there is to switch
  on a port that it had switched off itself.
- Trunk and uplink ports are passed to the switch as protected, so a write to
  one raises rather than cutting the link to another switch.

## Linting

- **ruff**: blocking
- **shellcheck**: blocking

## Related Repos

- [fpgas.online-site](https://github.com/fpgas-online/fpgas.online-site) -- Django web app (depends on this package)
- [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) -- Ansible deployment and SNMP config

## License

Apache 2.0
