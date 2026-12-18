"""The SSH health check, driven by a fake `ssh` on PATH."""

import dataclasses
import os
import stat
import textwrap

import pytest

from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.policy import Camera
from fleet_watchdog.probe import REMOTE_COMMAND, CameraUnreadable, SshProbe, parse_output, probe_all
from fleet_watchdog.switches import make_board

BOARD = make_board(2, 42, "10.21")


def cfg(**overrides):
    base = WatchdogConfig(
        mode="ssh", switches_config="/s",
        pib_network="10.21",
        ssh_key="/var/lib/fleet-watchdog/id_ed25519",
        known_hosts="/var/lib/fleet-watchdog/known_hosts", state_dir="/sd", nfs_root="/nfs",
        ssh_timeout=2,
    )
    return dataclasses.replace(base, **overrides)


def shown(load="loaded", active="active", sub="running", result="success", status="0"):
    """What `systemctl show` prints for the camera unit (order as systemd 257 prints it)."""
    return (f"Result={result}\nExecMainStatus={status}\nLoadState={load}\n"
            f"ActiveState={active}\nSubState={sub}\n")


def fake_ssh(tmp_path, monkeypatch, body):
    """Put an `ssh` on PATH that behaves as `body` says."""
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    script = d / "ssh"
    script.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body))
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ['PATH']}")


def test_the_command_pins_the_key_the_known_hosts_and_batch_mode():
    argv = SshProbe(cfg()).command(BOARD)
    assert argv[0] == "ssh"
    assert "-o" in argv and "BatchMode=yes" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "UserKnownHostsFile=/var/lib/fleet-watchdog/known_hosts" in argv
    assert "ConnectTimeout=2" in argv
    assert "-i" in argv
    assert "/var/lib/fleet-watchdog/id_ed25519" in argv
    assert argv[-2] == "pi@10.21.2.42"
    assert argv[-1] == REMOTE_COMMAND


def test_the_command_never_allocates_a_pty():
    """A pty would put the watchdog in the board's list of logged-in users."""
    argv = SshProbe(cfg()).command(BOARD)
    assert "-n" in argv
    assert "-t" not in argv


def test_a_healthy_board_reports_its_uptime_and_its_camera(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, '''
        print("""12345.67 98765.43
        Result=success
        ExecMainStatus=0
        LoadState=loaded
        ActiveState=active
        SubState=running""".replace(" " * 8, ""))
    ''')
    o = SshProbe(cfg())(BOARD)
    assert o.ok is True
    assert o.uptime_s == 12345.67
    assert o.camera is Camera.WORKING
    assert o.error is None


def test_a_nonzero_exit_is_a_failure(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, """
        import sys
        print("Permission denied (publickey).", file=sys.stderr)
        sys.exit(255)
    """)
    o = SshProbe(cfg())(BOARD)
    assert o.ok is False
    assert o.uptime_s is None
    assert "publickey" in o.error


def test_unparseable_output_is_a_failure(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, """
        print("cat: /proc/uptime: Input/output error")
    """)
    o = SshProbe(cfg())(BOARD)
    assert o.ok is False
    assert "uptime" in o.error


def test_empty_output_is_a_failure(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, """
        pass
    """)
    o = SshProbe(cfg())(BOARD)
    assert o.ok is False


def test_a_hanging_ssh_is_killed_and_reported(tmp_path, monkeypatch):
    """A board on stale NFS handles accepts the TCP connection and then never
    finishes the banner, so ConnectTimeout never fires. The hard timeout must."""
    fake_ssh(tmp_path, monkeypatch, """
        import time
        time.sleep(30)
    """)
    o = SshProbe(cfg(ssh_timeout=1))(BOARD)
    assert o.ok is False
    assert "timed out" in o.error


def test_a_host_key_mismatch_is_a_failure_not_a_crash(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, """
        import sys
        print("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", file=sys.stderr)
        sys.exit(255)
    """)
    o = SshProbe(cfg())(BOARD)
    assert o.ok is False
    assert "IDENTIFICATION HAS CHANGED" in o.error


def test_probe_all_returns_one_observation_per_board(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, f"""
        print({"100.0 200.0" + chr(10) + shown()!r})
    """)
    boards = [make_board(2, p, "10.21") for p in range(1, 6)]
    results = probe_all(SshProbe(cfg()), boards, concurrency=4)
    assert len(results) == 5
    assert {o.board for o in results} == set(boards)
    assert all(o.ok for o in results)


def test_probe_all_survives_a_probe_that_raises():
    def exploding(board):
        raise RuntimeError("boom")

    boards = [make_board(2, p, "10.21") for p in range(1, 4)]
    results = probe_all(exploding, boards, concurrency=2)
    assert len(results) == 3
    assert all(not o.ok for o in results)
    assert all("boom" in o.error for o in results)


# -- the camera, as the board's own fpgas-cam.service reports it -------------


def test_the_camera_unit_is_read_in_the_same_ssh_command():
    assert REMOTE_COMMAND.startswith("cat /proc/uptime; ")
    assert REMOTE_COMMAND.endswith(" fpgas-cam.service")
    for prop in ("LoadState", "ActiveState", "SubState", "Result", "ExecMainStatus"):
        assert prop in REMOTE_COMMAND


@pytest.mark.parametrize("show,expected", [
    (shown(), Camera.WORKING),
    (shown(active="failed", sub="failed", result="exit-code", status="78"), Camera.NONE),
    (shown(load="not-found", active="inactive", sub="dead"), Camera.NO_PACKAGE),
    # no video yet, or between two tries
    (shown(active="activating", sub="start"), Camera.NO_VIDEO),
    (shown(active="activating", sub="auto-restart", result="watchdog", status="1"), Camera.NO_VIDEO),
    # held by a process stuck in the kernel: first deactivating, then failed
    (shown(active="deactivating", sub="final-sigkill", result="exit-code", status="79"), Camera.NO_VIDEO),
    (shown(active="failed", sub="failed", result="exit-code", status="79"), Camera.NO_VIDEO),
    (shown(active="inactive", sub="dead"), Camera.NO_VIDEO),
    (shown(load="bad-setting", active="inactive", sub="dead"), Camera.NO_VIDEO),
    # 78 of the run before, while the unit is being started again
    (shown(active="activating", sub="start", status="78"), Camera.NO_VIDEO),
])
def test_what_each_state_of_the_camera_unit_means(show, expected):
    o = parse_output(BOARD, "500.0 900.0\n" + show)
    assert o.ok is True
    assert o.camera is expected


def test_a_dead_camera_says_what_the_unit_said():
    show = shown(active="failed", sub="failed", result="exit-code", status="79")
    o = parse_output(BOARD, "500.0 900.0\n" + show)
    assert "failed" in o.camera_detail
    assert "status 79" in o.camera_detail


@pytest.mark.parametrize("show", [
    "",
    shown().replace("ActiveState=active\n", ""),
    shown().replace("LoadState=loaded\n", ""),
    shown(status=""),
    shown(active="on-holiday"),
])
def test_a_camera_state_that_cannot_be_read_is_never_a_dead_camera(show):
    with pytest.raises(CameraUnreadable) as exc:
        parse_output(BOARD, "500.0 900.0\n" + show)
    assert exc.value.uptime_s == 500.0


def test_a_failing_systemctl_is_our_probe_error_not_a_dead_board(tmp_path, monkeypatch):
    """The board answered: it sent its uptime. That the second half of the
    command failed must not look like a board that does not answer, which is
    power-cycled."""
    fake_ssh(tmp_path, monkeypatch, """
        import sys
        print("500.0 900.0")
        print("Failed to connect to system scope bus", file=sys.stderr)
        sys.exit(1)
    """)
    [o] = probe_all(SshProbe(cfg()), [BOARD], concurrency=1)
    assert o.internal is True
    assert "Failed to connect to system scope bus" in o.error
    assert o.login_worked is True


def test_a_hanging_systemctl_is_our_probe_error_not_a_dead_board(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, """
        import time
        print("500.0 900.0", flush=True)
        time.sleep(60)
    """)
    [o] = probe_all(SshProbe(cfg(ssh_timeout=1)), [BOARD], concurrency=1)
    assert o.internal is True
    assert "timed out" in o.error


# -- it did not let us in, or it did not answer -----------------------------


@pytest.mark.parametrize("says,code,refused,foreign", [
    ("pi@10.21.2.42: Permission denied (publickey).", 255, True, False),
    ("Received disconnect from 10.21.2.42 port 22:2: Too many authentication failures", 255, True, False),
    ("kex_exchange_identification: Connection closed by remote host", 255, True, False),
    ("kex_exchange_identification: read: Connection reset by peer", 255, True, False),
    ("cat: error while loading shared libraries: Stale file handle", 127, True, False),
    ("ssh: connect to host 10.21.2.42 port 22: Connection timed out", 255, False, False),
    ("ssh: connect to host 10.21.2.42 port 22: No route to host", 255, False, False),
    ("ssh: connect to host 10.21.2.42 port 22: Connection refused", 255, False, False),
    ("ssh: connect to host 10.21.2.42 port 22: Connection reset by peer", 255, False, False),
    ("Connection timed out during banner exchange", 255, False, False),
    ("Host key verification failed.", 255, False, True),
])
def test_a_refused_login_is_told_from_no_answer_and_from_another_machine(
    tmp_path, monkeypatch, says, code, refused, foreign
):
    fake_ssh(tmp_path, monkeypatch, f"""
        import sys
        print({says!r}, file=sys.stderr)
        sys.exit({code})
    """)
    o = SshProbe(cfg())(BOARD)
    assert (o.ok, o.refused, o.foreign) == (False, refused, foreign)


def test_an_ssh_that_was_killed_here_says_nothing_about_the_board(tmp_path, monkeypatch):
    fake_ssh(tmp_path, monkeypatch, """
        import os
        os.kill(os.getpid(), 15)
    """)
    o = SshProbe(cfg())(BOARD)
    assert (o.ok, o.internal) == (False, True)


def test_an_ssh_that_cannot_be_started_says_nothing_about_the_board(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    o = SshProbe(cfg())(BOARD)
    assert (o.ok, o.internal) == (False, True)


def test_no_more_boards_are_asked_once_the_service_is_to_stop():
    asked = []
    boards = [make_board(2, port, "10.21") for port in range(1, 6)]
    got = probe_all(
        lambda b: (asked.append(b), parse_output(b, "", "timed out"))[1],
        boards, 1, stopping=lambda: len(asked) == 2,
    )
    assert asked == boards[:2]
    assert [o.board for o in got] == boards[:2]
