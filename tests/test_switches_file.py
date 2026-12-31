"""The switches file (infra renders /etc/fpgas/switches.yml): a fault in it is
named when the file is loaded, by the tool and by the PoE views alike."""

import sys

import pytest
import yaml

from snmp_switch import switches
from switch_setup import cli
from switch_setup.cli import SwitchesFileError, load_specs
from switch_setup.plan import SwitchSpec

HEAD = {"index": 1, "model": "gsm7252ps", "mgmt_host": "192.0.2.1", "access_ports": 40,
        "gateway_trunk_port": 47, "downstream_trunk_ports": [50], "house_uplink_port": 48,
        "management_vlan": 5}
TAIL = {"index": 2, "model": "s3300", "mgmt_host": "192.0.2.2", "access_ports": 48,
        "gateway_trunk_port": 51, "downstream_trunk_ports": [], "house_uplink_port": 52}


@pytest.fixture()
def write(tmp_path):
    path = tmp_path / "switches.yml"

    def to_file(content):
        path.write_text(content if isinstance(content, str) else yaml.safe_dump(content))
        return str(path)
    return to_file


def test_a_good_file_is_read_as_written(write):
    specs = load_specs(write({"switches": [HEAD, TAIL]}))
    assert specs == [SwitchSpec(**{**HEAD, "downstream_trunk_ports": (50,)}),
                     SwitchSpec(**{**TAIL, "downstream_trunk_ports": ()})]
    assert specs[1].management_vlan is None


def test_a_key_this_version_does_not_know_is_no_fault(write):
    # infra's template may be ahead of the installed package
    assert load_specs(write({"switches": [{**HEAD, "new_key": 1}]}))


@pytest.mark.parametrize("change, says", [
    # a quoted number: 47 == "47" is False, so the trunk would pass for a board port
    ({"gateway_trunk_port": "47"}, "gateway_trunk_port"),
    ({"house_uplink_port": "48"}, "house_uplink_port"),
    ({"downstream_trunk_ports": ["50"]}, "downstream_trunk_ports"),
    ({"downstream_trunk_ports": None}, "downstream_trunk_ports"),
    ({"downstream_trunk_ports": 50}, "downstream_trunk_ports"),
    ({"access_ports": "40"}, "access_ports"),
    ({"access_ports": 0}, "access_ports"),
    ({"access_ports": True}, "access_ports"),
    ({"access_ports": 60}, "access_ports"),        # the model has 52
    ({"gateway_trunk_port": 53}, "gateway_trunk_port"),
    ({"index": "1"}, "index"),
    ({"index": 0}, "index"),                       # VLANs 2001-2040
    ({"index": 3, "access_ports": 49}, "2349"),    # past the VLANs the tool owns
    ({"model": "gsm9999"}, "gsm9999"),
    ({"model": None}, "model"),
    ({"mgmt_host": ""}, "mgmt_host"),
    ({"mgmt_host": None}, "mgmt_host"),
    ({"management_vlan": "5"}, "management_vlan"),
    ({"management_vlan": 4095}, "management_vlan"),
])
def test_a_wrong_value_is_named(write, change, says):
    with pytest.raises(SwitchesFileError, match=says):
        load_specs(write({"switches": [{**HEAD, **change}]}))


@pytest.mark.parametrize("key", [k for k in HEAD if k != "management_vlan"])
def test_a_missing_key_is_named(write, key):
    with pytest.raises(SwitchesFileError, match=key):
        load_specs(write({"switches": [{k: v for k, v in HEAD.items() if k != key}]}))


@pytest.mark.parametrize("content", [
    "", "switches:", {"switches": []}, {"switches": {"1": HEAD}}, {"switch": [HEAD]},
    {"switches": ["gsm7252ps"]}, "switches: [", "just text",
])
def test_a_file_without_a_list_of_switches_is_a_fault(write, content):
    with pytest.raises(SwitchesFileError):
        load_specs(write(content))


def test_the_same_index_twice_is_a_fault(write):
    with pytest.raises(SwitchesFileError, match="index 1 .*twice"):
        load_specs(write({"switches": [HEAD, {**TAIL, "index": 1}]}))


def test_a_missing_file_is_a_fault(tmp_path):
    with pytest.raises(SwitchesFileError, match="nothing.yml"):
        load_specs(str(tmp_path / "nothing.yml"))


@pytest.mark.parametrize("read", [
    switches.configured_specs,
    lambda: switches.requested_port({"switch": 1, "port": 47}),
])
def test_the_views_answer_a_bad_file_as_a_configuration_error(write, monkeypatch, caplog, read):
    path = write({"switches": [{**HEAD, "gateway_trunk_port": "47"}]})
    monkeypatch.setenv(switches.CONFIG_ENV, path)
    with pytest.raises(switches.PoeConfigError) as err:
        read()
    # the text goes to a visitor: the file and what is wrong are in the log only
    assert path not in str(err.value) and "47" not in str(err.value)
    assert path in caplog.text and "gateway_trunk_port" in caplog.text


@pytest.mark.parametrize("content, index, says", [
    ({"switches": [{**HEAD, "access_ports": "40"}]}, "1", "access_ports"),
    ({"switches": [HEAD]}, "7", "switch 7 is not in"),
])
def test_the_tool_says_what_is_wrong_and_exits_1(
        write, monkeypatch, capsys, content, index, says):
    monkeypatch.setattr(sys, "argv", ["fpgas-switch-setup", "--config", write(content),
                                      "--switch", index, "--community", "sekrit", "--apply"])
    assert cli.main() == 1
    err = capsys.readouterr().err
    assert says in err and "sekrit" not in err


def test_an_action_the_tool_does_not_know_is_not_taken_for_done():
    from switch_setup.apply import _write
    with pytest.raises(ValueError, match="port_label"):
        _write(None, ("port_label", 3, "pi-sw2-p3"))


@pytest.mark.parametrize("job", ["gateway_trunk_port", "house_uplink_port", "downstream_trunk_ports"])
def test_a_port_with_another_job_is_no_boards_even_among_the_access_ports(write, job):
    # 12 is an access port by its number; only its job in the file excludes it
    spec, = load_specs(write({"switches": [{**HEAD, job: [12] if "ports" in job else 12}]}))
    assert not switches.is_access_port(spec, 12)
    assert switches.is_access_port(spec, 11) and switches.is_access_port(spec, 13)


@pytest.mark.parametrize("change, says", [
    ({"house_uplink_port": 47}, "port 47 is both gateway_trunk_port and house_uplink_port"),
    ({"downstream_trunk_ports": [47]}, "port 47 is both gateway_trunk_port and downstream_trunk_ports"),
    ({"downstream_trunk_ports": [48]}, "port 48 is both house_uplink_port and downstream_trunk_ports"),
    ({"downstream_trunk_ports": [50, 50]}, "port 50 is named twice in downstream_trunk_ports"),
])
def test_one_port_given_two_jobs_is_a_fault(write, change, says):
    # all outside the access range, where plan.desired_state does not look
    with pytest.raises(SwitchesFileError, match=f"switch entry 1: index 1: {says}"):
        load_specs(write({"switches": [{**HEAD, **change}]}))


def test_the_entry_with_a_port_given_two_jobs_is_the_one_named(write):
    with pytest.raises(SwitchesFileError, match="switch entry 2: index 2: port 52 is both gateway_trunk_port and "
                                                "house_uplink_port"):
        load_specs(write({"switches": [HEAD, {**TAIL, "gateway_trunk_port": 52}]}))


def test_the_tool_refuses_a_port_given_two_jobs_before_any_contact(write, monkeypatch, capsys):
    def no_contact(*args, **kwargs):
        raise AssertionError("a switch was contacted")
    monkeypatch.setattr(cli, "SyncSwitch", no_contact)
    monkeypatch.setattr(cli, "converge", no_contact)
    path = write({"switches": [{**HEAD, "house_uplink_port": 47}]})
    for apply in ([], ["--apply"]):
        monkeypatch.setattr(sys, "argv", ["fpgas-switch-setup", "--config", path, "--switch", "1",
                                          "--community", "sekrit", *apply])
        assert cli.main() == 1
        err = capsys.readouterr().err
        assert "port 47 is both gateway_trunk_port and house_uplink_port" in err and "sekrit" not in err
