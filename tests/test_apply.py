"""Integration tests against the library's in-process virtual switch.

Requires the net-snmp CLI tools (apt: snmp) for NetsnmpCliClient.
"""

import pytest
from netgear_switch import SyncSwitch, get_model
from netgear_switch.models import VlanMode
from netgear_switch.transport.sync.snmp_netsnmp_cli import NetsnmpCliClient
from netgear_switch.virtual.server import VirtualSwitch

from switch_setup.apply import NotConverged, converge
from switch_setup.plan import SwitchSpec

SPECS = [SwitchSpec(index=2, model="gsm7252ps", mgmt_host="unused",
                    access_ports=8, gateway_trunk_port=49,
                    downstream_trunk_ports=(50,), house_uplink_port=52)]


@pytest.fixture()
def mock_switch():
    vs = VirtualSwitch("gsm7252ps")
    vs.start()
    client = NetsnmpCliClient(f"{vs.host}:{vs.port}", vs.community)
    sw = SyncSwitch(get_model("gsm7252ps"), vs.host,
                    snmp_community=vs.community,
                    snmp_client=client, snmp_write_client=client)
    yield sw
    vs.stop()


def test_converge_then_idempotent(mock_switch):
    actions = converge(mock_switch, SPECS, 2, apply=True)
    assert actions  # first run had work to do
    vlans = {v.vlan_id: v for v in mock_switch.get_vlans()}
    assert vlans[2203].untagged_ports == frozenset({3})
    assert 49 in vlans[2203].tagged_ports
    assert dict(mock_switch.get_pvids())[3] == 2203
    assert 3 not in vlans[1].member_ports
    # second run: nothing left to do
    assert converge(mock_switch, SPECS, 2, apply=True) == []


def test_check_mode_writes_nothing(mock_switch):
    before = mock_switch.get_vlans()
    actions = converge(mock_switch, SPECS, 2, apply=False)
    assert actions
    assert mock_switch.get_vlans() == before


def test_board_ports_leave_the_vlans_they_were_in_before(mock_switch):
    # welland after the cutover (fpgas.online-poe #16, #18): board ports
    # converged to their own VLAN but still untagged in the old flat VLAN 21,
    # and one still in VLAN 5; the gateway trunk is in VLAN 21 as well.
    converge(mock_switch, SPECS, 2, apply=True)
    mock_switch.create_vlan(21, "fpgas")
    for port in (1, 2, 3, 49):
        mock_switch.set_vlan_membership(21, port, VlanMode.UNTAGGED, force=True)
    mock_switch.set_vlan_membership(5, 4, VlanMode.UNTAGGED, force=True)
    mock_switch.set_vlan_membership(5, 52, VlanMode.TAGGED, force=True)

    planned = converge(mock_switch, SPECS, 2, apply=False)
    assert planned == [("membership", 5, 4, VlanMode.EXCLUDED),
                       ("membership", 21, 1, VlanMode.EXCLUDED),
                       ("membership", 21, 2, VlanMode.EXCLUDED),
                       ("membership", 21, 3, VlanMode.EXCLUDED)]

    assert converge(mock_switch, SPECS, 2, apply=True) == planned
    vlans = {v.vlan_id: v for v in mock_switch.get_vlans()}
    assert vlans[21].member_ports == frozenset({49})   # trunk untouched
    # VLAN 5 is in the virtual switch's seed with ports of its own: only the
    # board ports (1-8) left it, the uplink and the rest stayed
    assert not vlans[5].member_ports & frozenset(range(1, 9))
    assert 52 in vlans[5].tagged_ports and 49 in vlans[5].member_ports
    assert vlans[2203].untagged_ports == frozenset({3})
    assert converge(mock_switch, SPECS, 2, apply=True) == []


def test_apply_fails_when_the_switch_did_not_take_the_change(mock_switch,
                                                             monkeypatch):
    converge(mock_switch, SPECS, 2, apply=True)
    mock_switch.create_vlan(21, "fpgas")
    mock_switch.set_vlan_membership(21, 3, VlanMode.UNTAGGED, force=True)
    # a switch that accepts the write and does nothing
    monkeypatch.setattr(mock_switch, "set_vlan_membership",
                        lambda *a, **k: None)
    with pytest.raises(NotConverged) as err:
        converge(mock_switch, SPECS, 2, apply=True)
    assert err.value.foreign == {3: [21]}
    assert "board port 3 is still a member of VLAN(s) 21" in str(err.value)
