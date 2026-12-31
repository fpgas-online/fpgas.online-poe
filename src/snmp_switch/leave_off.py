"""The first half of a power cycle, alone: a port switched off with the on it is owed recorded, and nothing else to
switch it back on but the switch poller (snmp_switch.owed). It is how the finisher is proven on a live gateway: a test
tool, for a port that no visitor can be using. The site's own command decides that (fpgas.online-site: the machine on
the port carries the label it was given, is not offered, has no boards and is not held) and then calls leave_off().
switch_on() is the way back by hand, should the finisher not come.

Both refuse rather than guess, and send nothing to the switch:

- a port that is not an access port of a per-port-VLAN switch, as the views bound it (PoeNotABoardPort,
  PoeRequestError), or no switch named (Refused): only those switches have a finisher, the legacy single switch has
  no poller;

and, with Refused and the reason:

- a port claimed by a Reset, a /power or another call here (the claim's hold has not run out);
- a port whose lock is taken: a cycle, a /power or the switch poller is switching it;

and leave_off() also refuses

- on a host that does not release leases (SNMP_SWITCH_LEASE_RELEASE): the port's lease would stay, and no record of
  its release would be published;
- a port that already owes an on (a record of a cycle not yet finished);
- when the switch poller has not finished the owed ons of a poll within `poller_max_age` seconds, or did not cover
  this port in it (a port its switches file gained after it started): without a live finisher for the port nothing
  would switch it back on, so nothing is cut.

switch_on() does none of those three, on purpose: it is the way back for exactly the case where the finisher did not
come, a record still owed and the poller perhaps dead, so refusing would leave no way back. It removes the record.
owed_on() reads a port's record and sends nothing to the switch: the site's command shows it before it switches a
port on.

leave_off() releases the port's leases as a Reset does (cause "power-cycle"), but waits for the release script to
finish: it runs in a command, whose process ends when it returns, and a release left running in the background then
ends with it (a transient systemd unit stops its whole cgroup), the lease gone but neither logged nor published. A
release that did not finish, and one whose record was not published (the site counts a power cut only from that
record), is ReleaseFailed.
"""

import logging

from snmp_switch import owed, release
from snmp_switch.policy import finisher_runs, hold_after, release_toggle_claim, seconds_until_toggle_allowed
from snmp_switch.switches import open_port, requested_port

log = logging.getLogger(__name__)

# The switch poller polls every 2 s: a stamp older than five of its polls means it is not polling.
POLLER_MAX_AGE = 10


class Refused(Exception):
    """Nothing was sent to the switch, for the reason the message gives."""


class SwitchFailed(Exception):
    """The switch did not confirm what was asked. The message says what is known and what is left to happen."""


class ReleaseFailed(Exception):
    """The port was switched off and its on recorded, but its lease release did not finish, or its record was not
    published: the message says which and why, and when the switch poller switches the port on."""


def _ref(switch, port):
    if switch is None:
        raise Refused("no switch named: only a port of a per-port-VLAN switch, named by its index, is switched here")
    # PoeNotABoardPort for a port that is no access port; PoeRequestError for a switch index where the legacy single
    # switch is configured (it has none), so every ref here is a per-port-VLAN switch's
    return requested_port({"port": port, "switch": switch})


def _claim(ref):
    wait = seconds_until_toggle_allowed(ref, leaves_on=True)
    if wait:
        raise Refused(f"{ref} is claimed: it was switched a moment ago, or is being switched; its hold ends in "
                      f"{wait} s")


def _owed(ref):
    """owed.owed(ref): a store that does not answer is PoeConfigError there."""
    return owed.owed(ref)


def owed_on(switch, port):
    """The on that access port `port` of switch `switch` is owed ({"due", "by", "id", "off_at"}: the record
    leave_off() returns the id of; off_at is None until the switch confirms the off), or None. Sends nothing to the
    switch. Refused, PoeRequestError and PoeNotABoardPort as for leave_off(); PoeConfigError when the store does not
    answer."""
    return _owed(_ref(switch, port))


def leave_off(switch, port, why, poller_max_age=POLLER_MAX_AGE):
    """Switch off access port `port` of switch `switch` as a power cycle does, and leave it off, its on recorded for
    the switch poller. `why` names the cycle in the record, the log and the board page's line.

    The port's claim is taken (refused when one is held) and given back once the off is done, on purpose: the abort,
    switch_on(), must not be held up by the hold after an on. So while the port is left off nothing holds off another
    Reset or /power on it; on a port no visitor can be using, only the management page's operator could send one.
    Its lock is held from before the record until the off is answered. The switch's answer starts the off, as a
    Reset's does: the on is due that answer's time plus what a Reset's off lasts on this host (SNMP_SWITCH_ON_AFTER_OFF
    where policy.finisher_runs(), otherwise views.OFF_SECONDS), and the poller switches the port on
    owed.FINISH_AFTER seconds after that.

    Once the off is answered and the board page told, the port's leases are released (cause "power-cycle") and the
    release script is waited for, at most release.TIMEOUT seconds.

    Returns {"ref", "off_at", "due", "id", "by"}: the times in seconds since the epoch, and the record's id. Raises
    Refused when nothing was sent, SwitchFailed when the switch did not confirm the off (the record then stays: the
    poller reads the port, and switches it on or removes the record), ReleaseFailed when the port is off but its lease
    release did not finish or its record was not published, PoeConfigError, PoeRequestError and PoeNotABoardPort as the views do."""
    from snmp_switch.views import OFF_SECONDS, tell_board_page

    ref = _ref(switch, port)
    off_seconds = hold_after(False) if finisher_runs() else OFF_SECONDS
    if not owed.poller_alive(poller_max_age, ref):
        raise Refused(f"the switch poller has not finished a poll of {ref} in the last {poller_max_age} s: nothing "
                      f"would switch it back on")
    if not release.enabled():
        raise Refused("this host does not release leases (SNMP_SWITCH_LEASE_RELEASE is not set): the port's lease "
                      "would stay, and no record of its release would be published")
    poe = open_port(ref)  # the configuration is complete before anything is claimed (PoeConfigError)
    _claim(ref)
    try:
        with owed.lock(ref) as held:
            if not held:
                raise Refused(f"{ref} is being switched at this moment (its lock is taken)")
            if _owed(ref) is not None:  # read under the lock: no cycle writes one while it is held
                raise Refused(f"{ref} already owes an on: a power cycle has not finished")
            rec = owed.record(ref, off_seconds, why)
            held.keep()
            try:
                off = poe.set(False)
            except Exception as e:
                log.exception("%s: switching off failed (%s)", ref, why)
                raise SwitchFailed(f"the switch did not answer the off of {ref}: the port may be off. The record "
                                   f"stays: the switch poller reads the port and switches it on") from e
            off_at = owed.now()
            if off != "off":
                raise SwitchFailed(f"the switch answered {off!r} to the off of {ref}. The record stays: the switch "
                                   f"poller reads the port and removes it")
            rec = owed.reschedule(ref, rec, off_at + off_seconds, off_at)
    finally:
        release_toggle_claim(ref)  # whatever happened: switch_on() must not be held up
    log.warning("%s: switched off and left off (%s): the switch poller owes it an on since %s", ref, why,
                owed.clock(rec["due"]))
    tell_board_page(ref, f"snmp: set power off at {owed.clock(off_at)}; on due at {owed.clock(rec['due'])}, "
                         f"from the switch poller ({why})", power=owed.off_power(off_at, rec["due"]))
    done = release.release_port_lease(ref.switch, ref.port, "power-cycle")  # waited for: the module's docstring
    # the release can take up to release.TIMEOUT, longer than the finisher's on: the port may be back on by now
    cut = (f"{ref} was switched off at {owed.clock(off_at)} and owes an on: the switch poller switches it on at about "
           f"{owed.clock(rec['due'] + owed.FINISH_AFTER)} unless it is switched on before")
    if done.outcome is release.Released.RELEASED_UNPUBLISHED:
        raise ReleaseFailed(f"{cut}. Its lease is released, but the record of the release was not published, so the "
                            f"site will not count this as a power cut: {done.said}")
    if done.outcome is release.Released.FAILED:
        raise ReleaseFailed(f"{cut}. But its lease release did not finish: {done.said}")
    return {"ref": ref, "off_at": off_at, "due": rec["due"], "id": rec["id"], "by": why}


def switch_on(switch, port, why):
    """The way back by hand, for when the finisher did not come. It does not refuse a port that owes an on, nor a
    switch poller that is not polling: those are exactly when it is needed. Switch access port `port` of switch
    `switch` on, as a /power on does: under its claim (kept: the port is held for SNMP_SWITCH_OFF_AFTER_ON, as after
    any on) and its lock, and the owed on, if any, removed once the switch confirmed it. Returns {"ref", "at",
    "owed"}: when the switch answered, and the record it removed (None when there was none). Raises Refused when
    nothing was sent, SwitchFailed when the switch did not confirm the on (the record, if any, then stays for the
    switch poller), PoeConfigError, PoeRequestError and PoeNotABoardPort as the views do."""
    from snmp_switch.views import tell_board_page

    ref = _ref(switch, port)
    poe = open_port(ref)
    _claim(ref)
    try:
        with owed.lock(ref) as held:
            if not held:
                raise Refused(f"{ref} is being switched at this moment (its lock is taken)")
            rec = _owed(ref)
            held.keep()
            try:
                on = poe.set(True)
            except Exception as e:
                log.exception("%s: switching on failed (%s)", ref, why)
                raise SwitchFailed(f"the switch did not answer the on of {ref}: the port may still be off") from e
            at = owed.now()
            if on != "on":
                raise SwitchFailed(f"the switch answered {on!r} to the on of {ref}: the port may still be off")
            owed.clear(ref)
            if rec is not None:
                owed.finished(ref, rec, at, owed.BY_HAND)  # the cycle it finished
            else:
                owed.forget_finished(ref)  # no cycle: as a /power on, it makes an earlier cycle's on old news
    except Exception:
        release_toggle_claim(ref)  # nothing is known to have been done: it can be tried again at once
        raise
    log.warning("%s: switched on by hand (%s)%s", ref, why, ", its owed on removed" if rec else "")
    tell_board_page(ref, f"snmp: set power on at {owed.clock(at)}, by hand ({why})",
                    power=owed.on_power(at, owed.BY_HAND))
    return {"ref": ref, "at": at, "owed": rec}
