"""The watchdog's on-disk configuration.

Rendered by the infra `fleet-watchdog` role to /etc/fpgas/watchdog.yml. Holds
no secrets: the SNMP write communities arrive in the environment instead (see
switches.community_for), exactly as the gunicorn PoE drop-in does it.

Every problem here is fatal. A watchdog that starts with a misread config is
worse than one that refuses to start: it power-cycles real hardware on rules
nobody wrote.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

import yaml


class ConfigError(ValueError):
    """The config file is missing a key, has an unknown one, or cannot be read
    as the type the setting needs."""


# Required keys have no default; everything else falls back to the spec's
# table. Keeping the defaults HERE rather than only in the Ansible template
# means --once against a hand-written file behaves the same as the service.
_DEFAULTS: dict[str, object] = {
    # What a port is judged on. "link" (the default): only a port that draws power, has no link and answers no ping
    # is ever cut (policy.decide_link); nothing logs in, and the camera is not looked at. "ssh": the wider rules,
    # by login and camera (policy.decide), which can cut a board somebody is using; on only where a site says so.
    "mode": "link",
    "interval": 300.0,
    "fail_threshold": 2,
    "ssh_timeout": 20.0,
    "probe_concurrency": 8,
    "poe_off_seconds": 30.0,
    "boot_grace": 300.0,
    "cycle_concurrency": 2,
    "breaker_fraction": 0.5,
    "breaker_min_failures": 3,
    "ssh_user": "pi",
    # Consecutive unhealthy sweeps (breaker tripped, or no occupied port found
    # at all) before the process exits non-zero and lets systemd restart it.
    "unhealthy_exit_after": 3,
    # Consecutive failed attempts to bring one port back to a usable state
    # before the watchdog stops trying and just reports it: clearing a fault,
    # reset the moment the port is in service; and power cycles of a board
    # that does not answer, reset when it answers.
    "max_recovery_attempts": 3,
    # Consecutive sweeps a board that answers may have a camera and send no
    # video before it is cycled. Longer than fail_threshold: the camera unit
    # gives itself three minutes to start and restarts itself on a failure.
    "camera_fail_threshold": 4,
    # Power cycles of one board for its camera before it is only reported.
    # Given back when the camera sends video. 0: report, never cycle.
    "max_camera_cycles": 2,
    # Power cycles in one sweep, for all reasons together. The rest waits.
    "max_cycles_per_sweep": 4,
    # Seconds after an update of the boards' root in which no board is
    # restarted: they reboot themselves then, one by one.
    "root_update_hold": 3600.0,
    # The narrow mode cuts only a port whose link this service saw up within this many seconds: a board that was up
    # and did not come back. One dead for longer is a person's job. Longer than a root deploy's wave of reboots plus
    # the time to give a port up (max_recovery_attempts cycles).
    "link_seen_window": 86400.0,
}

MODES = ("link", "ssh")

_REQUIRED = ("switches_config", "pib_network", "ssh_key", "known_hosts", "state_dir", "nfs_root")

# Settings of the regular restart of boards that work, which this service no
# longer does. Named so that a config still asking for it stops the service
# with the reason instead of looking like a typo.
_REMOVED = frozenset({
    "max_uptime_hours", "uptime_jitter_minutes", "hard_cap_hours",
    "max_scheduled_cycles_per_sweep",
})

_KNOWN = frozenset(_REQUIRED) | frozenset(_DEFAULTS) | {"exclude"}


@dataclass(frozen=True)
class WatchdogConfig:
    switches_config: str
    pib_network: str
    ssh_key: str
    known_hosts: str
    # Where the memory is kept across restarts (see memory.py).
    state_dir: str
    # The directory of the root the boards boot from, as this host sees it.
    nfs_root: str
    mode: str = "link"
    interval: float = 300.0
    fail_threshold: int = 2
    ssh_timeout: float = 20.0
    probe_concurrency: int = 8
    poe_off_seconds: float = 30.0
    boot_grace: float = 300.0
    cycle_concurrency: int = 2
    breaker_fraction: float = 0.5
    breaker_min_failures: int = 3
    ssh_user: str = "pi"
    unhealthy_exit_after: int = 3
    max_recovery_attempts: int = 3
    camera_fail_threshold: int = 4
    max_camera_cycles: int = 2
    max_cycles_per_sweep: int = 4
    root_update_hold: float = 3600.0
    link_seen_window: float = 86400.0
    exclude: Mapping[int, frozenset[int]] = field(default_factory=dict)


def load_config(path: str) -> WatchdogConfig:
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping, got {type(data).__name__}")

    for key in _REQUIRED:
        if key not in data:
            raise ConfigError(f"{path}: required key {key!r} is missing")

    removed = sorted(set(data) & _REMOVED)
    if removed:
        raise ConfigError(
            f"{path}: {', '.join(repr(k) for k in removed)}: not a setting of "
            f"this service any more. It restarts only boards that do not work; "
            f"the regular reset to default state is not part of it. Remove the key(s)."
        )

    # A typo must not load as a default. `fail_treshold: 9` silently leaving
    # fail_threshold at 2 is how a fleet gets cycled on a rule nobody wrote.
    unknown = sorted(set(data) - _KNOWN)
    if unknown:
        raise ConfigError(
            f"{path}: unknown key(s) {', '.join(repr(k) for k in unknown)}. "
            f"Known keys: {', '.join(sorted(_KNOWN))}"
        )

    kwargs: dict[str, object] = {k: data[k] for k in _REQUIRED}
    for key, default in _DEFAULTS.items():
        value = data.get(key, default)
        # YAML gives ints where the dataclass wants floats; normalise so
        # comparisons against timestamps never mix types surprisingly. Name the
        # key in the error: "could not convert string to float" alone leaves
        # the operator diffing the whole file.
        try:
            kwargs[key] = type(default)(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"{path}: {key!r} must be a {type(default).__name__}, got {value!r}"
            ) from exc

    if kwargs["mode"] not in MODES:
        raise ConfigError(f"{path}: 'mode' must be one of {', '.join(MODES)}, got {kwargs['mode']!r}")

    try:
        kwargs["exclude"] = {
            int(index): frozenset(int(p) for p in ports)
            for index, ports in (data.get("exclude") or {}).items()
        }
    except (AttributeError, TypeError, ValueError) as exc:
        raise ConfigError(
            f"{path}: 'exclude' must map a switch index to a list of ports, "
            f"got {data.get('exclude')!r}"
        ) from exc

    return WatchdogConfig(**kwargs)  # type: ignore[arg-type]
