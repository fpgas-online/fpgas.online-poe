"""Integration tests for the fpgas-switch-setup console script.

Runs the CLI as a real subprocess against the library's in-process
VirtualSwitch. Requires the net-snmp CLI tools (apt: snmp).
"""

import subprocess
import sys
import textwrap

import pytest
from netgear_switch.errors import WriteVerificationError
from netgear_switch.virtual.server import VirtualSwitch

from switch_setup import cli
from switch_setup.apply import InfraPortsChanged, NotConverged


def run_cli(*args, env_extra=None):
    import os
    env = os.environ | (env_extra or {})
    return subprocess.run(["uv", "run", "fpgas-switch-setup", *args],
                          capture_output=True, text=True, env=env)


def test_check_then_apply_then_clean(tmp_path):
    vs = VirtualSwitch("gsm7252ps")
    vs.start()
    try:
        cfg = tmp_path / "switches.yml"
        cfg.write_text(textwrap.dedent(f"""
            switches:
              - index: 2
                model: gsm7252ps
                mgmt_host: {vs.host}:{vs.port}
                access_ports: 4
                gateway_trunk_port: 49
                downstream_trunk_ports: [50]
                house_uplink_port: 52
                management_vlan: 5
        """))
        base = ["--config", str(cfg), "--switch", "2"]
        env = {"FPGAS_SWITCH_COMMUNITY": vs.community}
        r = run_cli(*base, env_extra=env)
        assert r.returncode == 2, r.stderr          # drift in check mode
        r = run_cli(*base, "--apply", env_extra=env)
        assert r.returncode == 0, r.stderr
        r = run_cli(*base, env_extra=env)
        assert r.returncode == 0, r.stderr          # now in sync
    finally:
        vs.stop()


CONFIG = """
switches:
  - index: 2
    model: gsm7252ps
    mgmt_host: switch.invalid
    access_ports: 4
    gateway_trunk_port: {gateway}
    downstream_trunk_ports: [50]
    house_uplink_port: 52
    management_vlan: 5
"""


def run_main(monkeypatch, tmp_path, converge=None, gateway=49):
    cfg = tmp_path / "switches.yml"
    cfg.write_text(CONFIG.format(gateway=gateway))
    if converge:
        monkeypatch.setattr(cli, "converge", converge)
    monkeypatch.setattr(sys, "argv", [
        "fpgas-switch-setup", "--config", str(cfg), "--switch", "2",
        "--community", "sekrit", "--apply"])
    return cli.main()


@pytest.mark.parametrize("error, code", [
    (NotConverged([("pvid", 2, 2202)], {}, {}), 3),
    (InfraPortsChanged("trunk port changed"), 3),
    (WriteVerificationError("did not verify", before=None, after=None), 1),
])
def test_exit_codes_and_what_was_done_is_still_printed(
        monkeypatch, tmp_path, capsys, error, code):
    def converge(sw, specs, index, *, apply, report, client):
        assert specs[0].management_vlan == 5
        report(("delete_vlan", 2199))
        raise error
    assert run_main(monkeypatch, tmp_path, converge) == code
    out, err = capsys.readouterr()
    assert out == "delete_vlan 2199\n"
    assert str(error) in err and "sekrit" not in err


def test_a_trunk_among_the_board_ports_is_an_error_before_any_contact(
        monkeypatch, tmp_path, capsys):
    assert run_main(monkeypatch, tmp_path, gateway=3) == 1
    assert "also an access port" in capsys.readouterr().err
