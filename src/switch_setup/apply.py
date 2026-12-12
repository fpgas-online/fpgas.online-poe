"""Read switch state, diff against desired, optionally apply.

The library checks each write it makes. What it cannot know, this module
checks: that no trunk or uplink port changed on the way (a membership write
sends the VLAN's whole port list, on the S3300 in two steps), also when the
write itself failed, and that the switch as a whole ends up as planned.
"""

import time
from collections.abc import Callable

from netgear_switch import SyncSwitch
from netgear_switch.errors import NetgearSwitchError
from netgear_switch.models import VLANInfo, VlanMode
from netgear_switch.protocols.snmp import oids
from netgear_switch.protocols.snmp.client import SnmpClient, SnmpError
from netgear_switch.protocols.snmp.parse import parse_vlans

from .plan import (
    OWN_RANGE,
    Action,
    SwitchSpec,
    absent_from_own_vlan,
    desired_state,
    diff,
    foreign_memberships,
)

LIVE_TRIES = 10  # the live table may follow the configured one with a delay
LIVE_WAIT = 2.0  # seconds between tries

# vlan -> {trunk, uplink or other non-board port: TAGGED or UNTAGGED}
InfraPorts = dict[int, dict[int, VlanMode]]


class ApplyError(RuntimeError):
    """The switch was written to and is not as planned."""


class NotConverged(ApplyError):
    """The switch still differs from the plan, after an apply or, in the live
    VLAN table only, with nothing left to write."""

    def __init__(self, remaining: list[Action], foreign: dict[int, list[int]],
                 absent: dict[int, int]):
        self.remaining = remaining
        self.foreign = foreign
        self.absent = absent
        lines = [f"switch not converged: "
                 f"{len(remaining)} action(s) still pending"]
        lines += [f"  pending: {' '.join(map(str, act))}" for act in remaining]
        lines += [f"  board port {port} is still a member of VLAN(s) "
                  f"{', '.join(map(str, vids))} besides its own"
                  for port, vids in sorted(foreign.items())]
        lines += [f"  board port {port} is not an untagged member of its own "
                  f"VLAN {vid}" for port, vid in sorted(absent.items())]
        super().__init__("\n".join(lines))


class InfraPortsChanged(ApplyError):
    """A write changed, or may have changed, a trunk or uplink port."""


def live_vlans(client: SnmpClient) -> list[VLANInfo]:
    """VLANs as the switch forwards them now (dot1qVlanCurrentTable), which is
    what fpgas.online-poe #16 was about; get_vlans gives the configured ones.

    Compare board ports only: a LAG's member ports are in the configured table
    and not in this one (welland switch 1, ports 49 and 51)."""
    egress = client.walk(oids.DOT1Q_VLAN_CURRENT_EGRESS)
    if not egress:  # how the library's walk gives a table that is not there
        raise SnmpError("the switch gives no live VLAN table "
                        "(dot1qVlanCurrentTable): isolation is not checked")
    return parse_vlans((), (), (), client.walk(oids.IF_TYPE), egress,
                       client.walk(oids.DOT1Q_VLAN_CURRENT_UNTAGGED))


def _infra_ports(vlans: list[VLANInfo], board_ports: frozenset[int]) -> InfraPorts:
    return {v.vlan_id: {p: VlanMode.TAGGED if p in v.tagged_ports
                        else VlanMode.UNTAGGED
                        for p in sorted(v.member_ports - board_ports)}
            for v in vlans}


def _write(sw: SyncSwitch, act: Action) -> None:
    match act:
        case ("create_vlan", vid, name):
            sw.create_vlan(vid, name)
        case ("membership", vid, port, mode):
            sw.set_vlan_membership(vid, port, mode, force=True)
        case ("pvid", port, vid):
            sw.set_pvid(port, vid, force=True)
        case ("delete_vlan", vid):
            sw.delete_vlan(vid, force=True)
        case _:
            raise ValueError(f"unknown action: {act}")


def _changed(was: InfraPorts, now: InfraPorts, act: Action
             ) -> list[tuple[int, int, VlanMode, VlanMode]]:
    """(vlan, port, mode before, mode now) of each non-board port that differs,
    in the VLANs that were there before; the port `act` is about is not one."""
    out = []
    for vid in sorted(was.keys() & now.keys()):
        for port in sorted(was[vid].keys() | now[vid].keys()):
            before = was[vid].get(port, VlanMode.EXCLUDED)
            after = now[vid].get(port, VlanMode.EXCLUDED)
            if before != after and act[:3] != ("membership", vid, port):
                out.append((vid, port, before, after))
    return out


def _put_back(sw: SyncSwitch, changed, was: InfraPorts, act: Action,
              board_ports: frozenset[int]) -> str:
    errors = []
    for vid, port, before, _ in changed:
        try:
            sw.set_vlan_membership(vid, port, before, force=True)
        except NetgearSwitchError as exc:  # the other ports still get their try
            errors.append(f"; port {port} in VLAN {vid}: {exc}")
    try:
        left = _changed(was, _infra_ports(sw.get_vlans(), board_ports), act)
    except NetgearSwitchError as exc:
        return f"NOT put back, as far as known: {exc}" + "".join(errors)
    if not left:
        return "put back, and read back as before"
    return ("NOT put back: " + ", ".join(f"port {port} in VLAN {vid}"
                                         for vid, port, _, _ in left)
            + "".join(errors))


def _checked_write(sw: SyncSwitch, act: Action, desired, was: InfraPorts) -> InfraPorts:
    """Do one action; returns the non-board ports' state after it.

    A write that answers with an error may have been carried out all the same
    (commitFailed, a lost reply), in part or whole, so the switch is read before
    the error counts: done is done, and a changed trunk port is never left unsaid.
    """
    error = None
    try:
        _write(sw, act)
    except NetgearSwitchError as exc:
        error = exc
    if error is None and act[0] != "membership":
        return was
    try:
        vlans = sw.get_vlans()
        pvids = dict(sw.get_pvids()) if error else {}
    except NetgearSwitchError as exc:
        lines = [f"the switch cannot be read after: {' '.join(map(str, act))}",
                 f"  {error or exc}"]
        if act[0] == "membership":
            lines.append(f"  trunk and uplink ports of VLAN {act[1]} before: "
                         + (", ".join(f"{p} {m.value}" for p, m in
                                      was.get(act[1], {}).items()) or "none"))
        raise InfraPortsChanged("\n".join(lines)) from (error or exc)
    now = _infra_ports(vlans, desired.board_ports)
    changed = _changed(was, now, act)
    if changed:
        result = _put_back(sw, changed, was, act, desired.board_ports)
        raise InfraPortsChanged("\n".join(
            [f"trunk or uplink ports changed during: {' '.join(map(str, act))}"]
            + [f"  port {port} in VLAN {vid}: was {before.value}, became {after.value}"
               for vid, port, before, after in changed]
            + [f"  {result}"])) from error
    if error and act in diff(vlans, pvids, desired):
        raise error
    return now


def converge(sw: SyncSwitch, specs: list[SwitchSpec], index: int, *, apply: bool,
             report: Callable[[Action], None] = lambda act: None,
             client: SnmpClient | None = None) -> list[Action]:
    """The actions to converge switch `index`; with `apply`, done and checked.

    `report` is called with each action once it is done. `client` reads the live
    VLAN table for the last check, which is also made when there is nothing to
    do; without it only the configured table is read."""
    desired = desired_state(specs, index)
    vlans = sw.get_vlans()
    actions = diff(vlans, dict(sw.get_pvids()), desired)
    if desired.management_vlan is None and any(
            act[0] == "membership" and act[1] not in OWN_RANGE for act in actions):
        raise ValueError(f"switch {index}: board ports are to leave VLANs outside "
                         "the per-port range, and the config has no management_vlan "
                         "to keep for last")
    if actions and not apply:
        return actions
    infra = _infra_ports(vlans, desired.board_ports)
    for act in actions:
        infra = _checked_write(sw, act, desired, infra)
        report(act)
    try:
        _check_result(sw, desired, infra, client)
    except NetgearSwitchError as exc:
        if not actions:
            raise  # nothing was written: an error like any other
        raise ApplyError("every action is done, but the switch cannot be read "
                         f"to check the result: {exc}") from exc
    return actions


def _check_result(sw: SyncSwitch, desired, infra: InfraPorts,
                  client: SnmpClient | None) -> None:
    after = sw.get_vlans()
    changed = _changed(infra, _infra_ports(after, desired.board_ports), ())
    if changed:  # by a create, PVID or delete, or by someone else meanwhile
        raise InfraPortsChanged("\n".join(
            ["trunk or uplink ports changed during: the run, not by a membership write"]
            + [f"  port {port} in VLAN {vid}: was {was.value}, became {now.value}"
               for vid, port, was, now in changed] + ["  NOT put back"]))
    remaining = diff(after, dict(sw.get_pvids()), desired)
    foreign = foreign_memberships(after, desired)
    absent = absent_from_own_vlan(after, desired)
    if client is not None and not remaining:
        for attempt in range(LIVE_TRIES):
            if attempt:
                time.sleep(LIVE_WAIT)
            live = live_vlans(client)
            foreign = foreign_memberships(live, desired)
            absent = absent_from_own_vlan(live, desired)
            if not foreign and not absent:
                break
    if remaining or foreign or absent:
        raise NotConverged(remaining, foreign, absent)
