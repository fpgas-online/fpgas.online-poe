"""fpgas-switch-setup's plan against the walks of welland's two real switches
(recorded read-only on 2026-10-09, tests/fixtures), replayed through the same
net-snmp client the tool uses.

The recorded switches are in the state fpgas.online-poe #16 and #18 describe:
every board port in its own VLAN, and still an untagged member of the VLAN it
was in before the per-port cutover. The plan must be exactly the removal of
those leftovers, and must touch nothing but board ports.
"""

from netgear_switch import SyncSwitch, get_model
from netgear_switch.models import VlanMode
from netgear_switch.transport.sync.snmp_netsnmp_cli import NetsnmpCliClient

from switch_setup.apply import converge, live_vlans
from switch_setup.plan import (
    SwitchSpec,
    absent_from_own_vlan,
    desired_state,
    foreign_memberships,
)
from tests.walk_runner import FIXTURES, WalkRunner

# welland's `switches:` (fpgas.online-infra host_vars), without the addresses
SPECS = [
    SwitchSpec(index=1, model="gsm7252ps", mgmt_host="walk-1.invalid",
               access_ports=40, gateway_trunk_port=47,
               downstream_trunk_ports=(50,), house_uplink_port=48,
               management_vlan=5),
    SwitchSpec(index=2, model="s3300", mgmt_host="walk-2.invalid",
               access_ports=48, gateway_trunk_port=51,
               downstream_trunk_ports=(), house_uplink_port=52,
               management_vlan=5),
]


def plan(index):
    spec = next(s for s in SPECS if s.index == index)
    runner = WalkRunner(FIXTURES / f"welland-switch{index}.walk")
    client = NetsnmpCliClient(spec.mgmt_host, "walk", runner=runner)
    sw = SyncSwitch(get_model(spec.model), spec.mgmt_host,
                    snmp_community="walk", snmp_client=client)
    return converge(sw, SPECS, index, apply=False), runner


def test_the_live_table_agrees_with_the_configured_one_for_every_board_port():
    # what the read-back after an apply relies on (link up or down)
    for spec in SPECS:
        runner = WalkRunner(FIXTURES / f"welland-switch{spec.index}.walk")
        client = NetsnmpCliClient(spec.mgmt_host, "walk", runner=runner)
        sw = SyncSwitch(get_model(spec.model), spec.mgmt_host,
                        snmp_community="walk", snmp_client=client)
        desired = desired_state(SPECS, spec.index)
        assert (foreign_memberships(live_vlans(client), desired)
                == foreign_memberships(sw.get_vlans(), desired) != {})
        assert absent_from_own_vlan(live_vlans(client), desired) == {}


def test_switch_1_plan_is_the_40_board_ports_leaving_vlan_21():
    actions, runner = plan(1)
    assert actions == [("membership", 21, p, VlanMode.EXCLUDED)
                       for p in range(1, 41)]
    assert {binary for binary, _ in runner.calls} <= {"snmpbulkwalk", "snmpget"}


def test_switch_2_plan_is_the_board_ports_leaving_vlans_5_21_and_121():
    actions, runner = plan(2)
    assert actions == (
        [("membership", 21, p, VlanMode.EXCLUDED)
         for p in range(1, 49) if p not in (41, 48)]
        + [("membership", 121, 48, VlanMode.EXCLUDED)]
        + [("membership", 5, 41, VlanMode.EXCLUDED)])   # management: last
    assert {binary for binary, _ in runner.calls} <= {"snmpbulkwalk", "snmpget"}
