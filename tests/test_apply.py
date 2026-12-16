"""Integration tests against the library's in-process virtual switch.

Requires the net-snmp CLI tools (apt: snmp) for NetsnmpCliClient.
"""

import dataclasses

import pytest
from netgear_switch import SyncSwitch, get_model
from netgear_switch.errors import WriteVerificationError
from netgear_switch.models import VlanMode
from netgear_switch.protocols.snmp import oids
from netgear_switch.protocols.snmp.client import SnmpError
from netgear_switch.protocols.snmp.parse import decode_port_bitmap
from netgear_switch.protocols.snmp.write import SetVarbind, encode_port_bitmap
from netgear_switch.transport.sync.snmp_netsnmp_cli import NetsnmpCliClient
from netgear_switch.virtual.server import VirtualSwitch

from switch_setup.apply import (
    ApplyError,
    InfraPortsChanged,
    NotConverged,
    converge,
)
from switch_setup.plan import SwitchSpec

SPECS = [SwitchSpec(index=2, model="gsm7252ps", mgmt_host="unused",
                    access_ports=8, gateway_trunk_port=49,
                    downstream_trunk_ports=(50,), house_uplink_port=52,
                    management_vlan=5)]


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
    assert planned == [("membership", 21, 1, VlanMode.EXCLUDED),
                       ("membership", 21, 2, VlanMode.EXCLUDED),
                       ("membership", 21, 3, VlanMode.EXCLUDED),
                       ("membership", 5, 4, VlanMode.EXCLUDED)]

    assert converge(mock_switch, SPECS, 2, apply=True) == planned
    vlans = {v.vlan_id: v for v in mock_switch.get_vlans()}
    assert vlans[21].member_ports == frozenset({49})   # trunk untouched
    # VLAN 5 is in the virtual switch's seed with ports of its own: only the
    # board ports (1-8) left it, the uplink and the rest stayed
    assert not vlans[5].member_ports & frozenset(range(1, 9))
    assert 52 in vlans[5].tagged_ports and 49 in vlans[5].member_ports
    assert vlans[2203].untagged_ports == frozenset({3})
    assert converge(mock_switch, SPECS, 2, apply=True) == []




# --- a real switch's faults, injected below the library: its own checks run ---

EGRESS = oids.DOT1Q_VLAN_STATIC_EGRESS
UNTAGGED = oids.DOT1Q_VLAN_STATIC_UNTAGGED


class FaultyClient(NetsnmpCliClient):
    """The real client; `fault(client, varbinds, send)` decides what becomes of
    each SET PDU, `send()` being the SET itself."""

    fault = None

    def set_many(self, varbinds):
        def send():
            NetsnmpCliClient.set_many(self, varbinds)
        if self.fault is None:
            send()
        else:
            self.fault(varbinds, send)


def faulty_switch(model):
    vs = VirtualSwitch(model)
    vs.start()
    client = FaultyClient(f"{vs.host}:{vs.port}", vs.community)
    sw = SyncSwitch(get_model(model), vs.host, snmp_community=vs.community,
                    snmp_client=client, snmp_write_client=client)
    return vs, client, sw


S3300_SPECS = [dataclasses.replace(SPECS[0], model="s3300",
                                   gateway_trunk_port=51,
                                   downstream_trunk_ports=())]


@pytest.fixture()
def s3300():
    """welland's switch 2 in small: converged, then board ports 1-3 back in
    VLAN 21, 4 in the management VLAN 5; trunk 51 and uplink 52 tagged in both."""
    vs, client, sw = faulty_switch("s3300")
    converge(sw, S3300_SPECS, 2, apply=True, client=client)
    have = {v.vlan_id for v in sw.get_vlans()}
    for vid, boards in ((5, (4,)), (21, (1, 2, 3))):
        if vid not in have:
            sw.create_vlan(vid, f"v{vid}")
        for port in boards:
            sw.set_vlan_membership(vid, port, VlanMode.UNTAGGED, force=True)
        for port in (51, 52):
            sw.set_vlan_membership(vid, port, VlanMode.TAGGED, force=True)
    yield vs, client, sw
    vs.stop()


def vlan(sw, vid):
    return next(v for v in sw.get_vlans() if v.vlan_id == vid)


def test_s3300_board_ports_leave_and_the_management_vlan_is_written_last(s3300):
    _, _, sw = s3300
    done = []
    converge(sw, S3300_SPECS, 2, apply=True, report=done.append)
    assert done == [("membership", 21, p, VlanMode.EXCLUDED) for p in (1, 2, 3)] + [
        ("membership", 5, 4, VlanMode.EXCLUDED)]
    for vid in (5, 21):
        assert {51, 52} <= vlan(sw, vid).tagged_ports
        assert not vlan(sw, vid).member_ports & frozenset(range(1, 9))
    assert converge(sw, S3300_SPECS, 2, apply=True) == []


def raw_set(client, oid, value, kind):
    """A SET past the fault; the virtual switch does not see edits to its state."""
    NetsnmpCliClient.set_many(client, [SetVarbind(oid, value, kind)])


def untag_trunk_and_lose_the_reply(client, vid, times=1):
    """The S3300 un-tags the trunk on the egress write, and the reply is lost,
    so the library never sends the untagged list that would put it right."""
    left = [times]

    def fault(varbinds, send):
        send()
        if varbinds[0].oid == f"{EGRESS}.{vid}" and left[0]:
            left[0] -= 1
            oid = f"{UNTAGGED}.{vid}"
            ports = decode_port_bitmap(client.get([oid])[0].value)
            raw_set(client, oid, encode_port_bitmap(ports | {51}, width_bytes=7), "x")
            raise SnmpError("Timeout: No Response")
    return fault


def test_a_trunk_port_changed_by_a_half_done_write_is_put_back(s3300):
    _, client, sw = s3300
    client.fault = untag_trunk_and_lose_the_reply(client, 21)
    done = []
    with pytest.raises(InfraPortsChanged) as err:
        converge(sw, S3300_SPECS, 2, apply=True, report=done.append)
    assert 51 in vlan(sw, 21).tagged_ports           # put back
    assert done == []                                # and the run stopped there
    assert vlan(sw, 5).member_ports >= {4}           # VLAN 5 never written
    assert "port 51 in VLAN 21: was tagged, became untagged" in str(err.value)
    assert "put back" in str(err.value)
    client.fault = None
    converge(sw, S3300_SPECS, 2, apply=True)
    assert converge(sw, S3300_SPECS, 2, apply=True) == []


def test_a_trunk_port_that_cannot_be_put_back_is_reported(s3300):
    _, client, sw = s3300
    client.fault = untag_trunk_and_lose_the_reply(client, 21, times=99)
    with pytest.raises(InfraPortsChanged) as err:
        converge(sw, S3300_SPECS, 2, apply=True)
    assert "NOT put back" in str(err.value)
    assert "port 51 in VLAN 21: was tagged, became untagged" in str(err.value)


def test_losing_the_switch_after_a_write_says_what_the_trunks_were(s3300, monkeypatch):
    _, client, sw = s3300

    def gone(varbinds, send):
        send()

        def no_answer(oid):
            raise SnmpError("Timeout: No Response")
        monkeypatch.setattr(client, "walk", no_answer)
        raise SnmpError("Timeout: No Response")
    client.fault = gone
    with pytest.raises(InfraPortsChanged) as err:
        converge(sw, S3300_SPECS, 2, apply=True)
    assert "cannot be read" in str(err.value)
    assert "VLAN 21 before: 51 tagged, 52 tagged" in str(err.value)


def test_a_write_that_took_effect_but_answered_an_error_does_not_stop_the_run(s3300):
    # commitFailed on a write that was applied: the switches do this
    _, client, sw = s3300

    def fault(varbinds, send):
        send()
        if varbinds[0].oid.startswith(UNTAGGED):
            raise SnmpError("commitFailed")
    client.fault = fault
    assert len(converge(sw, S3300_SPECS, 2, apply=True)) == 4
    client.fault = None
    assert converge(sw, S3300_SPECS, 2, apply=True) == []


def test_a_write_the_switch_drops_stops_the_run():
    vs, client, sw = faulty_switch("gsm7252ps")
    try:
        converge(sw, SPECS, 2, apply=True)
        sw.create_vlan(21, "fpgas")
        sw.set_vlan_membership(21, 3, VlanMode.UNTAGGED, force=True)
        client.fault = lambda varbinds, send: None   # accepted, not acted on
        done = []
        with pytest.raises(WriteVerificationError):
            converge(sw, SPECS, 2, apply=True, report=done.append)
        assert done == []
    finally:
        vs.stop()


def test_fails_when_the_live_table_still_has_the_board_port(s3300, monkeypatch):
    # configured membership gone, frames still forwarded: dot1qVlanCurrentTable
    _, client, sw = s3300
    monkeypatch.setattr("switch_setup.apply.LIVE_WAIT", 0)
    walk, stale = client.walk, client.walk(oids.DOT1Q_VLAN_CURRENT_EGRESS)
    monkeypatch.setattr(client, "walk", lambda oid: (
        stale if oid == oids.DOT1Q_VLAN_CURRENT_EGRESS else walk(oid)))
    with pytest.raises(NotConverged) as err:
        converge(sw, S3300_SPECS, 2, apply=True, client=client)
    assert err.value.foreign == {1: [21], 2: [21], 3: [21], 4: [5]}
    assert "board port 3 is still a member of VLAN(s) 21" in str(err.value)
    # nothing is left to write, and a second run still says so
    for apply in (True, False):
        with pytest.raises(NotConverged) as err:
            converge(sw, S3300_SPECS, 2, apply=apply, client=client)
        assert err.value.remaining == [] and err.value.foreign[4] == [5]


def live_table(client, monkeypatch, egress=None, untagged=None):
    """Make the live VLAN table's two walks answer egress(vbs), untagged(vbs)."""
    walk = client.walk
    edit = {oids.DOT1Q_VLAN_CURRENT_EGRESS: egress,
            oids.DOT1Q_VLAN_CURRENT_UNTAGGED: untagged}
    monkeypatch.setattr("switch_setup.apply.LIVE_WAIT", 0)
    monkeypatch.setattr(client, "walk", lambda oid: (
        edit[oid](walk(oid)) if edit.get(oid) else walk(oid)))


def test_a_healthy_switch_passes_the_live_check_with_nothing_to_write(s3300):
    _, client, sw = s3300
    converge(sw, S3300_SPECS, 2, apply=True, client=client)
    for apply in (True, False):
        assert converge(sw, S3300_SPECS, 2, apply=apply, client=client) == []


def test_a_switch_without_a_live_table_is_not_called_converged(s3300, monkeypatch):
    # the library's walk gives an absent table as an empty one
    _, client, sw = s3300
    live_table(client, monkeypatch, egress=lambda vbs: [])
    with pytest.raises(ApplyError, match="no live VLAN table"):
        converge(sw, S3300_SPECS, 2, apply=True, client=client)
    for apply in (True, False):      # nothing to write now: an ordinary error
        with pytest.raises(SnmpError, match="no live VLAN table"):
            converge(sw, S3300_SPECS, 2, apply=apply, client=client)


@pytest.mark.parametrize("part", ["egress", "untagged"])
def test_a_board_port_missing_from_its_own_vlan_in_the_live_table(
        s3300, monkeypatch, part):
    _, client, sw = s3300
    converge(sw, S3300_SPECS, 2, apply=True, client=client)
    live_table(client, monkeypatch, **{
        part: lambda vbs: [vb for vb in vbs if not vb.oid.endswith(".2203")]})
    with pytest.raises(NotConverged) as err:
        converge(sw, S3300_SPECS, 2, apply=True, client=client)
    assert err.value.absent == {3: 2203} and err.value.foreign == {}
    assert ("board port 3 is not an untagged member of its own VLAN 2203"
            in str(err.value))


def test_losing_the_switch_when_nothing_was_written_is_a_plain_error(
        s3300, monkeypatch):
    _, client, sw = s3300
    converge(sw, S3300_SPECS, 2, apply=True, client=client)

    def gone(vbs):
        raise SnmpError("Timeout: No Response")
    live_table(client, monkeypatch, egress=gone)
    with pytest.raises(SnmpError, match="Timeout"):
        converge(sw, S3300_SPECS, 2, apply=True, client=client)


def test_fails_when_a_later_write_undoes_an_earlier_one(s3300):
    _, client, sw = s3300

    def fault(varbinds, send):
        send()
        if varbinds[0].oid == f"{UNTAGGED}.5":
            raw_set(client, f"{oids.DOT1Q_PVID}.2", "1", "u")
    client.fault = fault
    with pytest.raises(NotConverged) as err:
        converge(sw, S3300_SPECS, 2, apply=True)
    assert err.value.remaining == [("pvid", 2, 2202)]


def untag_trunks(client, vid, ports):
    """What the S3300 might do to ports already in the VLAN on the egress SET."""
    oid = f"{UNTAGGED}.{vid}"
    now = decode_port_bitmap(client.get([oid])[0].value)
    raw_set(client, oid, encode_port_bitmap(now | ports, width_bytes=7), "x")


def test_a_trunk_untagged_between_the_two_sets_is_tagged_again_by_the_second(s3300):
    _, client, sw = s3300

    def fault(varbinds, send):
        send()
        oid = varbinds[0].oid
        if oid.startswith(f"{EGRESS}."):
            untag_trunks(client, int(oid.rsplit(".", 1)[1]), {51, 52})
    client.fault = fault
    converge(sw, S3300_SPECS, 2, apply=True, client=client)
    for vid in (5, 21):
        assert {51, 52} <= vlan(sw, vid).tagged_ports


def test_one_port_that_cannot_be_put_back_does_not_keep_the_others_from_it(
        s3300, monkeypatch):
    _, client, sw = s3300
    write = sw.set_vlan_membership

    def membership(vid, port, mode, **kw):
        if port == 51:
            raise SnmpError("no")
        write(vid, port, mode, **kw)
        if port == 1:
            untag_trunks(client, 21, {51, 52})
    monkeypatch.setattr(sw, "set_vlan_membership", membership)
    with pytest.raises(InfraPortsChanged) as err:
        converge(sw, S3300_SPECS, 2, apply=True)
    assert 52 in vlan(sw, 21).tagged_ports
    assert "NOT put back: port 51 in VLAN 21;" in str(err.value)


def test_a_trunk_port_changed_by_another_write_is_reported_at_the_end(s3300):
    _, client, sw = s3300
    converge(sw, S3300_SPECS, 2, apply=True)
    sw.set_pvid(2, 21, force=True)

    def fault(varbinds, send):
        send()
        untag_trunks(client, 5, {51})
    client.fault = fault
    with pytest.raises(InfraPortsChanged) as err:
        converge(sw, S3300_SPECS, 2, apply=True)
    assert "port 51 in VLAN 5: was tagged, became untagged" in str(err.value)


def test_losing_the_switch_at_the_final_check_is_not_a_plain_error(s3300, monkeypatch):
    _, client, sw = s3300

    def no_answer(oid):
        raise SnmpError("Timeout: No Response")

    def report(act):
        if act[1] == 5:  # the last one
            monkeypatch.setattr(client, "walk", no_answer)
    with pytest.raises(ApplyError, match="cannot be read to check the result"):
        converge(sw, S3300_SPECS, 2, apply=True, report=report)


def test_a_live_table_that_follows_late_is_waited_for(s3300, monkeypatch):
    _, client, sw = s3300
    monkeypatch.setattr("switch_setup.apply.LIVE_WAIT", 0)
    walk, stale = client.walk, client.walk(oids.DOT1Q_VLAN_CURRENT_EGRESS)
    done, late = [], [stale, stale, stale]
    monkeypatch.setattr(client, "walk", lambda oid: (
        late.pop() if oid == oids.DOT1Q_VLAN_CURRENT_EGRESS and len(done) == 4 and late
        else walk(oid)))
    converge(sw, S3300_SPECS, 2, apply=True, client=client, report=done.append)
    assert late == []


@pytest.mark.parametrize("apply", [True, False])
def test_without_a_management_vlan_no_other_vlan_is_touched(s3300, apply):
    _, _, sw = s3300
    specs = [dataclasses.replace(S3300_SPECS[0], management_vlan=None)]
    before = sw.get_vlans()
    with pytest.raises(ValueError, match="management_vlan"):
        converge(sw, specs, 2, apply=apply)
    assert sw.get_vlans() == before
