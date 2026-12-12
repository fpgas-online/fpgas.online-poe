"""Pure derivation of desired switch state from the fpgas.online formulas.

Spec: fpgas.online-infra docs/superpowers/specs/
2026-08-14-vlan-per-port-network-design.md
"""

from dataclasses import dataclass

from netgear_switch.models import VLANInfo, VlanMode

OWN_RANGE = range(2101, 2349)  # the only VLAN IDs this tool may create/delete
# Besides those VLANs, the tool owns every board (access) port's membership in
# EVERY VLAN: a board port is an untagged member of its own VLAN and of nothing
# else (fpgas.online-poe #16, #18). A removal outside OWN_RANGE rewrites that
# VLAN's whole port list, trunk and uplink ports included: the plan never asks
# for a change to those, and apply.py checks after each write that none came.


def vlan_id(s: int, p: int) -> int:
    return 2000 + 100 * s + p


def hostname(s: int, p: int) -> str:
    return f"pi-sw{s}-p{p}"


@dataclass(frozen=True)
class SwitchSpec:
    index: int
    model: str
    mgmt_host: str
    access_ports: int
    gateway_trunk_port: int
    downstream_trunk_ports: tuple[int, ...]
    house_uplink_port: int
    management_vlan: int | None = None  # the VLAN the switch is managed in


def _block(spec: SwitchSpec) -> frozenset[int]:
    return frozenset(vlan_id(spec.index, p) for p in range(1, spec.access_ports + 1))


@dataclass(frozen=True)
class DesiredState:
    vlans: dict[int, str]
    untagged: dict[int, int]          # access port -> its vlan
    tagged: dict[int, frozenset[int]]  # trunk port -> vlan set
    pvids: dict[int, int]
    board_ports: frozenset[int]        # access ports: in their own VLAN only
    management_vlan: int | None = None


def desired_state(specs: list[SwitchSpec], index: int) -> DesiredState:
    spec = next(s for s in specs if s.index == index)
    # A trunk or uplink counted as a board port would be taken out of every
    # VLAN but one: the gateway, or the switch itself, would go off the network.
    for role, port in [("gateway_trunk_port", spec.gateway_trunk_port),
                       ("house_uplink_port", spec.house_uplink_port),
                       *[("downstream_trunk_ports", p)
                         for p in spec.downstream_trunk_ports]]:
        if port <= spec.access_ports:
            raise ValueError(f"switch {index}: port {port} ({role}) is also an "
                             f"access port (access_ports: {spec.access_ports})")
    behind = frozenset().union(
        *[_block(s) for s in specs if s.index > index] or [frozenset()])
    # This switch's own access VLANs (named for the Pi on each port) plus the
    # "behind" transit VLANs. Every VLAN tagged onto a trunk/downlink port must
    # exist on the switch first, so downstream switches' blocks are created here
    # as transit VLANs -- otherwise set_vlan_membership fails with
    # "VLAN <id> does not exist" on the first behind VLAN.
    vlans = {vid: f"transit-{vid}" for vid in behind}
    vlans.update({vlan_id(index, p): hostname(index, p)
                  for p in range(1, spec.access_ports + 1)})
    tagged = {spec.gateway_trunk_port: _block(spec) | behind}
    for port in spec.downstream_trunk_ports:
        tagged[port] = behind
    return DesiredState(
        vlans=vlans,
        untagged={p: vlan_id(index, p) for p in range(1, spec.access_ports + 1)},
        tagged=tagged,
        pvids={p: vlan_id(index, p) for p in range(1, spec.access_ports + 1)},
        board_ports=frozenset(range(1, spec.access_ports + 1)),
        management_vlan=spec.management_vlan,
    )


Action = tuple


def foreign_memberships(current_vlans: list[VLANInfo],
                        desired: DesiredState) -> dict[int, list[int]]:
    """Board port -> the VLANs it is a member of besides its own, sorted.

    Membership is the egress set (member_ports), tagged or untagged. The
    untagged bitmap alone is not membership: gsm7252ps defaults it to all
    ports on every VLAN while the egress bitmap is empty.
    """
    found: dict[int, list[int]] = {}
    for vlan in sorted(current_vlans, key=lambda v: v.vlan_id):
        for port in sorted(desired.board_ports & vlan.member_ports):
            if vlan.vlan_id != desired.untagged[port]:
                found.setdefault(port, []).append(vlan.vlan_id)
    return found


def absent_from_own_vlan(current_vlans: list[VLANInfo],
                         desired: DesiredState) -> dict[int, int]:
    """Board port -> its own VLAN, for each one that is not an untagged member.

    That takes BOTH the egress (member) set AND the untagged set. Some models
    (gsm7252ps) default every VLAN's untagged bitmap to all ports while the
    egress bitmap is empty, so checking untagged_ports alone wrongly concludes
    the port is a member and never adds it to egress -- leaving the port unable
    to receive frames (DHCP OFFER never egresses to it).
    """
    by_id = {v.vlan_id: v for v in current_vlans}
    return {port: vid for port, vid in sorted(desired.untagged.items())
            if vid not in by_id
            or port not in by_id[vid].member_ports & by_id[vid].untagged_ports}


def diff(current_vlans: list[VLANInfo], current_pvids: dict[int, int],
         desired: DesiredState) -> list[Action]:
    """Actions to converge, in an order that never strands a port:
    1. create missing VLANs
    2. trunk tagged memberships (path to gateway exists first)
    3. access untagged memberships
    4. access PVIDs (port must already be a member)
    5. access ports leave every VLAN but their own, whatever its ID and
       whether tagged or untagged (only after the PVID has moved to the
       port's own VLAN, so no port is left with a PVID it is not in). The
       management VLAN comes last: a write that leaves a trunk port changed
       stops the run before the VLAN the switch is managed through. A change
       between the S3300's two SETs is not seen this way, the second repairs
       it; measured on that switch, the first SET un-tags no trunk port (#25)
    6. delete stale VLANs in OWN_RANGE
    VLANs are created and deleted only in OWN_RANGE. Outside it, the only
    writes are step 5's removals of board ports.
    """
    by_id = {v.vlan_id: v for v in current_vlans}
    creates: list[Action] = []
    trunk: list[Action] = []
    access: list[Action] = []
    pvids: list[Action] = []
    leave: list[Action] = []
    deletes: list[Action] = []

    for vid, name in sorted(desired.vlans.items()):
        if vid not in by_id:
            creates.append(("create_vlan", vid, name))

    for port, vids in sorted(desired.tagged.items()):
        for vid in sorted(vids):
            cur = by_id.get(vid)
            if cur is None or port not in cur.tagged_ports:
                trunk.append(("membership", vid, port, VlanMode.TAGGED))

    for port, vid in absent_from_own_vlan(current_vlans, desired).items():
        access.append(("membership", vid, port, VlanMode.UNTAGGED))

    for port, vid in sorted(desired.pvids.items()):
        if current_pvids.get(port) != vid:
            pvids.append(("pvid", port, vid))

    foreign = foreign_memberships(current_vlans, desired)
    for vid, port in sorted(((vid, port) for port, vids in foreign.items()
                             for vid in vids),
                            key=lambda vp: (vp[0] == desired.management_vlan, vp)):
        leave.append(("membership", vid, port, VlanMode.EXCLUDED))

    for vid in sorted(by_id):
        if vid in OWN_RANGE and vid not in desired.vlans:
            deletes.append(("delete_vlan", vid))

    return creates + trunk + access + pvids + leave + deletes
