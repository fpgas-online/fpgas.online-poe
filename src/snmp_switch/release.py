"""Release a board port's DHCP leases on the gateway.

The release itself is fpgas.online-infra's ``fpgas-release-port-lease``, run as root through one sudoers rule that
names that script. It takes nothing but the port's interface (``v<vlan>``) and a cause word; it finds the port's
addresses and leases itself, releases them with dnsmasq's ``dhcp_release``/``dhcp_release6``, checks the lease file,
and logs each release. Off unless the site sets ``SNMP_SWITCH_LEASE_RELEASE = True`` (the gateway converge does,
where it installs the script), so a host without the script never calls sudo.
"""

import enum
import logging
import subprocess
import threading
from dataclasses import dataclass

from django.conf import settings

from switch_setup.plan import vlan_id

log = logging.getLogger(__name__)

SUDO = "/usr/bin/sudo"
SCRIPT = "/usr/local/sbin/fpgas-release-port-lease"
CAUSES = ("link-down", "power-cycle", "power-off", "down-port")
# The script's own worst case: a 30 s wait for another release's lock, then 10 s per tool, 8 s for the lease file and
# a few seconds of reads: about 61 s (81 s only if every limit, publishing included, were hit at once). The poller's systemd watchdog (WatchdogSec=120, fpgas.online-infra) must stay
# above this; it is kept alive before each release.
TIMEOUT = 75
# The script's exit when it released the leases but a record of the release did not reach the broker
# (fpgas.online-infra PR 450): 0 released and published (or nothing to release), 1 failed, 2 refused.
RELEASED_UNPUBLISHED = 3


def enabled():
    return bool(getattr(settings, "SNMP_SWITCH_LEASE_RELEASE", False))


def argv(switch, port, cause):
    if cause not in CAUSES:
        raise ValueError(f"unknown cause {cause!r}")
    return [SUDO, "-n", SCRIPT, f"v{vlan_id(switch, port)}", "--cause", cause]


def _run(switch, port, cause):
    """Run the script and wait, at most TIMEOUT seconds: (its exit status, or None when it did not run or did not
    finish; what it said, or why it did not run)."""
    try:
        done = subprocess.run(argv(switch, port, cause), capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return None, f"the release script did not finish in {TIMEOUT} s"
    except OSError as exc:
        return None, f"the release script did not run: {exc}"
    return done.returncode, (done.stderr or done.stdout).strip()[-300:]  # the end: the script's summary line is last


class Released(enum.Enum):
    """What a release came to."""
    RELEASED = "released"  # the script confirmed it (exit 0): released, logged and published, or nothing to release
    RELEASED_UNPUBLISHED = "released, not published"  # exit RELEASED_UNPUBLISHED: the leases are gone, a record lost
    FAILED = "failed"  # any other exit, or the script did not run or did not finish


@dataclass(frozen=True)
class Release:
    """A release's outcome (Released) and `said`: the script's words, or why it did not run or finish."""
    outcome: Released
    said: str = ""


def _outcome(code):
    if code == 0:
        return Released.RELEASED
    return Released.RELEASED_UNPUBLISHED if code == RELEASED_UNPUBLISHED else Released.FAILED


def release_port_lease(switch, port, cause):
    """Release the port's leases and wait for the script, at most TIMEOUT seconds. Returns a Release. Where the site
    does not release leases nothing runs, and it is RELEASED with words that say so: there is nothing to release
    (leave_off refuses such a site before it switches anything). RELEASED_UNPUBLISHED is logged as a warning, FAILED
    as an error; callers decide the rest."""
    if not enabled():
        return Release(Released.RELEASED, "this site does not release leases (SNMP_SWITCH_LEASE_RELEASE is not set)")
    code, said = _run(switch, port, cause)
    outcome = Released.FAILED if code is None else _outcome(code)
    if outcome is Released.RELEASED_UNPUBLISHED:
        log.warning("switch %s port %s: lease release (%s): released, but a record was not published: %s", switch,
                    port, cause, said)
    elif outcome is Released.FAILED:
        said = said if code is None else f"the release script exited {code}: {said}"
        log.error("switch %s port %s: lease release (%s) failed: %s", switch, port, cause, said)
    return Release(outcome, said)


def start_release(switch, port, cause):
    """Start a release and return at once (the PoE views: a request must not wait for dhcp_release6). The outcome
    is in the script's log line; a failure to start is logged here."""
    if not enabled():
        return
    try:
        child = subprocess.Popen(argv(switch, port, cause), start_new_session=True)
    except OSError as exc:
        log.error("switch %s port %s: lease release (%s) did not start: %s", switch, port, cause, exc)
        return

    def reap():
        try:
            code = child.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            log.error("switch %s port %s: lease release (%s) still running after %d s", switch, port, cause, TIMEOUT)
            return
        outcome = _outcome(code)
        if outcome is Released.RELEASED_UNPUBLISHED:
            log.warning("switch %s port %s: lease release (%s): released, but a record was not published (exit %d)",
                        switch, port, cause, code)
        elif outcome is Released.FAILED:
            log.error("switch %s port %s: lease release (%s) exited %d", switch, port, cause, code)

    threading.Thread(target=reap, daemon=True).start()
