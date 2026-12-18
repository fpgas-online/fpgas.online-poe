"""One whole sweep: enumerate, probe, decide, cycle, log."""

import logging
import os
import signal
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from netgear_switch.virtual.server import VirtualSwitch

from fleet_watchdog import memory
from fleet_watchdog.cli import main
from fleet_watchdog.config import load_config
from fleet_watchdog.policy import BoardState, Camera, Decision, Observation, Reason
from fleet_watchdog.service import Watchdog
from fleet_watchdog.switches import make_board

DELIVERING = {44, 48}


@pytest.fixture()
def virtual_switch():
    vs = VirtualSwitch("gsm7228ps")
    vs.start()
    yield vs
    vs.stop()


@pytest.fixture()
def config_path(virtual_switch, tmp_path, monkeypatch):
    (tmp_path / "root/etc").mkdir(parents=True)
    switches = tmp_path / "switches.yml"
    switches.write_text(textwrap.dedent(f"""
        switches:
          - index: 2
            model: s3300
            mgmt_host: {virtual_switch.host}:{virtual_switch.port}
            access_ports: 48
            gateway_trunk_port: 51
            downstream_trunk_ports: []
            house_uplink_port: 52
    """))
    watchdog = tmp_path / "watchdog.yml"
    watchdog.write_text(textwrap.dedent(f"""
        switches_config: {switches}
        pib_network: "10.21"
        ssh_key: /k
        known_hosts: /kh
        state_dir: {tmp_path}
        nfs_root: {tmp_path}/root
        mode: ssh
        poe_off_seconds: 30
    """))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_2", virtual_switch.community)
    return str(watchdog)


def all_ok(uptime_s=3600.0):
    def probe(board):
        return Observation(board=board, ok=True, uptime_s=uptime_s, error=None)
    return probe


def all_dead(board_ports=None):
    def probe(board):
        if board_ports is None or board.port in board_ports:
            return Observation(board=board, ok=False, uptime_s=None, error="timed out")
        return Observation(board=board, ok=True, uptime_s=3600.0, error=None)
    return probe


def watchdog(config_path, probe):
    """A service whose login has worked before on both powered ports."""
    wd = Watchdog(load_config(config_path), probe=probe, sleep=lambda s: None)
    wd.states = {make_board(2, p, "10.21"): BoardState(answered=True) for p in DELIVERING}
    return wd


def delivering_boards(wd):
    snapshots, _ = wd.scan()
    return [s.board for s in snapshots if s.delivering]


def poe_detect(wd, port):
    sw = wd.switch(2)
    return next(p for p in sw.get_poe() if p.port == port).detect.value


def test_concurrent_cycles_share_one_switch_handle(config_path):
    """run_cycles calls cycle() on several threads, and two boards on one
    switch is the common case. Without a lock each thread can build its own
    SyncSwitch and silently discard all but the last."""
    wd = watchdog(config_path, all_ok())
    with ThreadPoolExecutor(8) as pool:
        handles = list(pool.map(lambda _: wd.switch(2), range(8)))
    assert len({id(h) for h in handles}) == 1


def test_a_sweep_finds_the_delivering_ports(config_path):
    wd = watchdog(config_path, all_ok())
    d = wd.sweep()
    assert d.occupied == len(DELIVERING)
    assert d.failed == 0


def test_the_first_sweep_cycles_nothing(config_path):
    wd = watchdog(config_path, all_dead())
    wd.sweep()
    assert poe_detect(wd, 44) == "delivering"


def test_a_board_failing_twice_is_cycled(config_path):
    """Two boards occupied, one dead: one failure is under the breaker's count
    floor of 3, so the breaker stays out of the way and the board is cycled.

    Sweep 1 is the observe-only first sweep and counts failure 1. Sweep 2
    counts failure 2, reaches the threshold and cycles.
    """
    wd = watchdog(config_path, all_dead({44}))
    wd.sweep()
    d = wd.sweep()
    assert 44 in [b.port for b, _ in d.cycles]
    assert poe_detect(wd, 44) == "delivering"  # off, dwell, back on


def test_a_board_whose_camera_stays_dark_is_cycled_through_the_switch(config_path, caplog):
    def probe(board):
        camera = Camera.NO_VIDEO if board.port == 44 else Camera.WORKING
        return Observation(board=board, ok=True, uptime_s=36000.0, error=None, camera=camera)

    wd = watchdog(config_path, probe)
    for _ in range(3):
        assert wd.sweep().cycles == ()
    with caplog.at_level(logging.WARNING):
        d = wd.sweep()
    assert [(b.port, why) for b, why in d.cycles] == [(44, Reason.CAMERA)]
    assert any("pi-sw2-p44" in r.message and "cycling PoE: camera sends no video" in r.message for r in caplog.records)
    assert poe_detect(wd, 44) == "delivering"  # off, dwell, back on


def test_a_dry_run_decides_but_changes_nothing(config_path, monkeypatch):
    wd = watchdog(config_path, all_dead({44}))
    wd.sweep()
    calls = []
    monkeypatch.setattr(wd, "cycle", lambda board, reason: calls.append(board))
    d = wd.sweep(dry_run=True)
    assert 44 in [b.port for b, _ in d.cycles]
    assert calls == []


def test_a_cycled_board_starts_its_boot_grace(config_path):
    wd = watchdog(config_path, all_dead({44}))
    wd.sweep()
    wd.sweep()
    board = next(b for b in wd.states if b.port == 44)
    assert wd.states[board].last_cycle is not None


def test_a_sweep_logs_a_summary(config_path, caplog):
    wd = watchdog(config_path, all_ok())
    with caplog.at_level(logging.INFO):
        wd.sweep()
    assert any("occupied=2" in r.message for r in caplog.records)


def test_a_cycle_is_logged_with_the_board_and_the_reason(config_path, caplog):
    wd = watchdog(config_path, all_dead({44}))
    wd.sweep()
    with caplog.at_level(logging.WARNING):
        wd.sweep()
    assert any("pi-sw2-p44" in r.message and "cycling PoE: unreachable" in r.message for r in caplog.records)


def test_a_failed_cycle_still_starts_its_boot_grace(config_path, monkeypatch):
    """The finally in cycle() must run even when cycle_port raises, so a port
    that will not come back is not hammered every sweep."""
    wd = watchdog(config_path, all_dead({44}))
    monkeypatch.setattr(
        "fleet_watchdog.service.cycle_port",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dwell interrupted")),
    )
    board = next(b for b in delivering_boards(wd) if b.port == 44)
    wd.cycle(board, Reason.UNREACHABLE)
    assert wd.states[board].last_cycle is not None


def test_a_failed_cycle_attempts_to_restore_power(config_path, monkeypatch, caplog):
    """A cycle that dies between the off and the on leaves the port dark. The
    next sweep switches it on (see test_watchdog_power), but that is up to five
    minutes away, so cycle() tries at once."""
    wd = watchdog(config_path, all_dead({44}))
    monkeypatch.setattr(
        "fleet_watchdog.service.cycle_port",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dwell interrupted")),
    )
    board = next(b for b in delivering_boards(wd) if b.port == 44)
    with caplog.at_level(logging.ERROR):
        wd.cycle(board, Reason.UNREACHABLE)
    assert any("power restored after the failed cycle" in r.message for r in caplog.records)
    assert poe_detect(wd, 44) == "delivering"


def test_a_failed_cycle_that_cannot_restore_power_says_so(config_path, monkeypatch, caplog):
    """When even the restore attempt fails, the operator needs a message that
    says power may genuinely be off and how to recover it by hand."""
    wd = watchdog(config_path, all_dead({44}))
    monkeypatch.setattr(
        "fleet_watchdog.service.cycle_port",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dwell interrupted")),
    )
    board = next(b for b in delivering_boards(wd) if b.port == 44)
    sw = wd.switch(2)
    monkeypatch.setattr(
        sw, "set_poe", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("snmp down"))
    )
    with caplog.at_level(logging.ERROR):
        wd.cycle(board, Reason.UNREACHABLE)
    assert any("COULD NOT RESTORE POWER" in r.message for r in caplog.records)


def test_the_signal_handler_sets_the_shutdown_flag(config_path):
    wd = watchdog(config_path, all_ok())
    assert wd._shutdown is False
    wd._request_shutdown(15, None)  # SIGTERM
    assert wd._shutdown is True


def test_run_exits_immediately_when_shutdown_is_already_set(config_path):
    """The role's own handler restarts this service on a change of its config
    or its unit, which sends SIGTERM. run() must actually stop, not just
    record that it was asked to."""
    wd = watchdog(config_path, all_ok())
    wd._shutdown = True
    calls = []
    wd.sweep = lambda dry_run=False: calls.append(1)
    wd.run()
    assert calls == []


def test_run_sleeps_the_remaining_interval_between_sweeps(config_path):
    """Sweeps never overlap: the loop sleeps max(0, interval - elapsed)."""
    wd = watchdog(config_path, all_ok())
    clocks = iter([0.0, 5.0, 12.0, 14.0])
    wd.clock = lambda: next(clocks)
    sleeps = []
    wd.wait = lambda s: sleeps.append(s)

    calls = []

    def fake_sweep(dry_run=False):
        calls.append(1)
        if len(calls) == 2:
            wd._shutdown = True
        return Decision(occupied=2, failed=0)

    wd.sweep = fake_sweep
    assert wd.run() == 0
    assert len(calls) == 2
    assert sleeps == [pytest.approx(wd.cfg.interval - 5.0)]


def test_a_raising_sweep_exits_rather_than_looping_forever(config_path, caplog):
    """The old loop caught every exception and kept going, so a watchdog whose
    switches.yml had gone missing logged a traceback every five minutes while
    systemd reported the unit active and healthy. Nothing outside the journal
    could tell. Exiting hands the problem to systemd, which can escalate to a
    `failed` unit."""
    wd = watchdog(config_path, all_ok())
    wd.wait = lambda s: None

    def fake_sweep(dry_run=False):
        raise RuntimeError("switches.yml is corrupt")

    wd.sweep = fake_sweep
    with caplog.at_level(logging.ERROR):
        assert wd.run() == 1
    assert any("exiting so systemd restarts" in r.message for r in caplog.records)
    # The traceback has to survive: it names the actual cause.
    assert any(r.exc_info for r in caplog.records)


def test_a_switch_that_cannot_be_reached_does_not_kill_the_sweep(tmp_path, monkeypatch, caplog):
    """If pointing at a closed port makes this slow (the SNMP client may retry
    for tens of seconds), replace the unreachable host with
    `monkeypatch.setattr(Watchdog, "switch", raises)` where `raises` throws
    OSError. The behaviour under test is that one switch's failure is logged
    and skipped, not how the failure is produced."""
    (tmp_path / "root/etc").mkdir(parents=True)
    switches = tmp_path / "switches.yml"
    switches.write_text(textwrap.dedent("""
        switches:
          - index: 3
            model: s3300
            mgmt_host: 127.0.0.1:1
            access_ports: 48
            gateway_trunk_port: 51
            downstream_trunk_ports: []
            house_uplink_port: 52
    """))
    watchdog_yml = tmp_path / "watchdog.yml"
    watchdog_yml.write_text(textwrap.dedent(f"""
        switches_config: {switches}
        pib_network: "10.21"
        ssh_key: /k
        known_hosts: /kh
        state_dir: {tmp_path}
        nfs_root: {tmp_path}/root
        mode: ssh
    """))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_3", "public")
    wd = Watchdog(load_config(str(watchdog_yml)), probe=all_ok(), sleep=lambda s: None)
    with caplog.at_level(logging.ERROR):
        d = wd.sweep()
    assert d.occupied == 0
    assert any("switch 3" in r.message for r in caplog.records)


def test_the_first_look_names_a_board_that_does_not_answer(config_path, tmp_path, monkeypatch, caplog):
    """Before the service has ever run: no memory, and no directory for one.
    One sweep proposes no cycle; what an operator reads from it is which
    boards do not work.

    caplog, not capsys: main() calls logging.basicConfig(stream=sys.stdout),
    which does nothing after the first call in this test session.
    """
    monkeypatch.setattr(
        "fleet_watchdog.probe.SshProbe.__call__",
        lambda self, board: Observation(
            board=board, ok=board.port != 44, uptime_s=60.0 if board.port != 44 else None,
            error="timed out",
        ),
    )
    config = tmp_path / "first-look.yml"
    absent = tmp_path / "absent"
    with open(config_path) as f:
        config.write_text(f.read().replace(f"state_dir: {tmp_path}", f"state_dir: {absent}"))
    with caplog.at_level(logging.INFO):
        rc = main(["--config", str(config), "--once", "--dry-run"])
    assert rc == 0
    assert not absent.exists()
    assert any("pi-sw2-p44" in r.message and "login has never worked" in r.message for r in caplog.records)
    assert any("cycling=0" in r.message for r in caplog.records)


def test_the_cli_runs_one_sweep_and_exits_zero(config_path, capsys):
    rc = main([
        "--config", config_path, "--once", "--dry-run",
        "--probe-command", "true",
    ])
    assert rc == 0


def test_the_cli_rejects_a_missing_config(tmp_path):
    with pytest.raises(SystemExit):
        main(["--config", str(tmp_path / "nope.yml"), "--once"])


def test_the_cli_refuses_a_memory_it_cannot_read(config_path, tmp_path):
    (tmp_path / memory.FILE_NAME).write_text("{")
    with pytest.raises(SystemExit, match="ports.json is not what this service writes"):
        main(["--config", config_path, "--once", "--dry-run"])


def test_the_cli_refuses_to_learn_from_the_stand_in_probe(config_path):
    """It calls every powered port reachable, so every one would become ours."""
    with pytest.raises(SystemExit, match="needs --dry-run"):
        main(["--config", config_path, "--once", "--probe-command", "true"])


# -- the real program, and real signals -------------------------------------


@pytest.fixture()
def program(config_path, tmp_path):
    """Starts the service as systemd does, with an ssh that finds every board well."""
    ssh = tmp_path / "bin/ssh"
    ssh.parent.mkdir()
    ssh.write_text(
        "#!/bin/sh\necho 99999.0 1\n"
        "printf 'LoadState=not-found\\nActiveState=inactive\\nSubState=dead\\n"
        "Result=success\\nExecMainStatus=0\\n'\n"
    )
    ssh.chmod(0o755)
    started = []

    def start(until):
        """Returns once the service has written a line with `until` in it."""
        process = subprocess.Popen(
            [sys.executable, "-u", "-c", "import sys; from fleet_watchdog.cli import main; sys.exit(main())",
             "--config", config_path],
            env={**os.environ, "PATH": f"{ssh.parent}:{os.environ['PATH']}"},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        started.append(process)
        lines = []
        for line in process.stdout:
            lines.append(line)
            if until in line:
                return process
        pytest.fail("".join(lines))

    yield start
    for process in started:
        process.kill()
        process.wait()


def faulted_port(wd):
    return next(p for p in wd.switch(2).get_poe() if p.port == 46)


def wait_until_off(wd):
    while faulted_port(wd).admin_enabled:
        pass


def test_sigterm_between_two_sweeps_ends_the_service(program):
    service = program("sweep: ")
    time.sleep(3)  # its last line is written before the wait: let it get there
    assert service.poll() is None
    service.send_signal(signal.SIGTERM)
    assert service.wait(20) == 0


def test_sigterm_with_a_port_off_ends_the_service_with_the_port_on(config_path, program):
    """The virtual switch's port 46 starts with a PoE fault, so the first sweep
    switches it off and on."""
    wd = watchdog(config_path, all_ok())
    service = program("clearing its PoE fault")
    wait_until_off(wd)
    service.send_signal(signal.SIGTERM)
    assert service.wait(30) == 0
    assert faulted_port(wd).admin_enabled


def test_a_service_killed_with_a_port_off_switches_it_on_when_it_starts_again(config_path, program):
    wd = watchdog(config_path, all_ok())
    service = program("clearing its PoE fault")
    wait_until_off(wd)
    service.kill()
    service.wait()
    assert not faulted_port(wd).admin_enabled
    program("was left off by this service; switched it on")
    assert faulted_port(wd).admin_enabled
