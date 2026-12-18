"""No port is left off by this service, and no board loses its power for a
reason that is gone. A switch in memory, no board, no network."""

import logging
import time

import pytest
from netgear_switch import PoEDetect
from netgear_switch.snmp_write import PoeCycleTimeouts

from fleet_watchdog import memory
from fleet_watchdog.cli import main
from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.policy import BoardState, Camera, Observation, Reason
from fleet_watchdog.service import Watchdog
from fleet_watchdog.switches import make_board
from tests.watchdog_fakes import FakeSwitch, FakeSwitchWatchdog

BOARDS = [make_board(2, port, "10.21") for port in range(1, 7)]
DEAD, FAULTED, EMPTY = BOARDS[0], BOARDS[4], BOARDS[5]


class Killed(BaseException):
    """What SIGKILL is to a process: nothing after it runs."""


def ok(board, camera=Camera.NONE):
    return Observation(board=board, ok=True, uptime_s=36000.0, error=None, camera=camera)


def silent(board):
    return Observation(board=board, ok=False, uptime_s=None, error="timed out")


def ports(faulted=False):
    detect = {b.port: PoEDetect.DELIVERING for b in BOARDS}
    detect[FAULTED.port] = PoEDetect.FAULT if faulted else PoEDetect.SEARCHING
    detect[EMPTY.port] = PoEDetect.SEARCHING
    return FakeSwitch(detect)


@pytest.fixture()
def build(tmp_path):
    (tmp_path / "root/etc").mkdir(parents=True)
    made = []

    def make(switch, probe=None, **settings):
        cfg = WatchdogConfig(
            mode="ssh", switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh",
            state_dir=str(tmp_path), nfs_root=str(tmp_path / "root"), **settings,
        )
        wd = FakeSwitchWatchdog(
            cfg, {2: switch}, BOARDS, sleep=lambda s: None, clock=lambda: 1000.0 * len(made),
            probe=probe or (lambda b: silent(b) if b == DEAD else ok(b)),
            poe_timeouts=PoeCycleTimeouts(0.0, 0.0, 0.0),
        )
        made.append(wd)
        for board in BOARDS[:4]:
            wd.states.setdefault(board, BoardState(answered=True))
        return wd

    return make


def on_disk(tmp_path):
    return memory.load(str(tmp_path), "10.21")


def due(wd, board=DEAD):
    """The next sweep restarts it."""
    wd.first_sweep = False
    wd.states[board].consecutive_failures = 5
    return wd


def said(caplog, *words):
    return any(all(w in r.message for w in words) for r in caplog.records)


# -- written down before the off, and out after the on ----------------------


@pytest.mark.parametrize("board,faulted", [(DEAD, False), (FAULTED, True)])
def test_a_port_is_written_down_before_it_goes_off_and_out_once_it_is_on(build, tmp_path, board, faulted):
    switch = ports(faulted)
    seen = []
    set_poe = switch.set_poe

    def spy(port, on):
        seen.append((port, on, on_disk(tmp_path)[board].switched_off))
        set_poe(port, on)

    switch.set_poe = spy
    wd = due(build(switch))
    if faulted:
        wd.probe = ok
    wd.sweep()
    assert seen[0] == (board.port, False, True)
    assert switch.off == set()
    assert on_disk(tmp_path)[board].switched_off is False


@pytest.mark.parametrize("board,faulted", [(DEAD, False), (FAULTED, True)])
@pytest.mark.parametrize("settings", [{}, {"exclude": {2: frozenset({1, 5})}}])
def test_a_service_that_was_killed_with_a_port_off_switches_it_on_first(
    build, tmp_path, caplog, board, faulted, settings
):
    switch = ports(faulted)
    wd = due(build(switch))
    if faulted:
        wd.probe = ok

    def die(*args):
        raise Killed

    wd.sleep = die
    wd.switch_on = die
    with pytest.raises(Killed):
        wd.sweep()
    assert switch.off == {board.port}

    new = build(switch, probe=ok, **settings)
    scan = new.scan
    new.scan = lambda: (switch.log.append("scan"), scan())[1]
    switch.log.clear()
    with caplog.at_level(logging.WARNING):
        new.sweep()
    assert switch.log[:2] == [(board.port, True), "scan"]
    assert switch.off == set()
    assert said(caplog, str(board), "was left off by this service; switched it on")
    assert on_disk(tmp_path)[board].switched_off is False


def test_a_dry_run_only_reports_a_port_that_was_left_off(build, caplog):
    switch = ports()
    switch.off.add(DEAD.port)
    wd = build(switch, probe=ok)
    wd.states[DEAD].switched_off = True
    with caplog.at_level(logging.WARNING):
        wd.sweep(dry_run=True)
    assert switch.log == []
    assert said(caplog, str(DEAD), "would switch it on")
    assert not said(caplog, "did not switch it off")


def test_a_port_that_cannot_be_switched_on_stays_written_down_and_is_tried_again(build, tmp_path, caplog):
    switch = ports()
    wd = due(build(switch))
    wd.sleep = lambda s: setattr(switch, "deaf", True)  # from the dwell on
    with caplog.at_level(logging.ERROR):
        wd.sweep()
    assert switch.off == {DEAD.port}
    assert said(caplog, str(DEAD), "COULD NOT RESTORE POWER")
    assert on_disk(tmp_path)[DEAD].switched_off is True

    switch.deaf = False
    wd.sweep()
    assert switch.off == set()
    assert on_disk(tmp_path)[DEAD].switched_off is False


def test_a_fault_that_does_not_go_away_leaves_the_port_on(build, tmp_path, caplog):
    """The switch never shows the port off in time, and it must not stay off."""
    switch = ports(faulted=True)
    get_poe = switch.get_poe

    def stuck():
        for p in (rows := get_poe()):
            p.detect = PoEDetect.FAULT if p.port == FAULTED.port else p.detect
        return rows

    switch.get_poe = stuck
    wd = build(switch, probe=ok)
    with caplog.at_level(logging.ERROR):
        wd.sweep()
    assert (FAULTED.port, False) in switch.log
    assert switch.off == set()
    assert said(caplog, str(FAULTED), "did not turn off")


def test_the_attempts_to_clear_a_fault_survive_a_restart(build):
    switch = ports(faulted=True)
    for _ in range(5):
        build(switch, probe=ok).sweep()
    assert switch.log.count((FAULTED.port, False)) == 3


def test_a_port_is_not_switched_off_when_that_cannot_be_written_down(build, monkeypatch):
    switch = ports()
    wd = due(build(switch))
    wd.sweep(dry_run=True)

    def full(*args):
        raise memory.MemoryUnusable("no space left")

    monkeypatch.setattr("fleet_watchdog.service.memory.save", full)
    with pytest.raises(memory.MemoryUnusable):
        wd.cycle(DEAD, Reason.UNREACHABLE)
    assert switch.log == []


def test_a_reading_that_fails_does_not_end_a_power_cycle(build):
    """The port is off, and the dwell has to be as long as it should be."""
    switch = ports()
    slept = []
    get_poe = switch.get_poe
    state = {"failed": False}

    def flaky():
        if switch.off and not state["failed"]:
            state["failed"] = True
            raise OSError("no answer")
        return get_poe()

    wd = due(build(switch))
    wd.poe_timeouts = PoeCycleTimeouts(5.0, 5.0, 0.0)
    wd.sleep = slept.append
    switch.get_poe = flaky
    wd.sweep()
    assert state["failed"] and 30.0 in slept
    assert switch.log == [(1, False), (1, True)]


# -- a person's "off" is not undone -----------------------------------------


@pytest.mark.parametrize("board,faulted", [(DEAD, False), (FAULTED, True)])
def test_an_off_by_a_person_after_our_on_stays(build, tmp_path, caplog, board, faulted):
    """The wait for the board to draw power is a minute long."""
    switch = ports(faulted)
    wd = due(build(switch))
    if faulted:
        wd.probe = ok
    wd.poe_timeouts = PoeCycleTimeouts(5.0, 5.0, 0.0)
    recorded = []

    def wait(seconds):
        recorded.append(on_disk(tmp_path)[board].switched_off)
        switch.off.add(board.port)
        wd._shutdown = len(recorded) == 3

    wd.sleep = lambda s: switch.detect.update({board.port: PoEDetect.FAULT})
    wd.wait = wait
    wd.sweep()
    assert recorded == [False] * 3
    assert switch.log == [(board.port, False), (board.port, True)]
    assert switch.off == {board.port}


def test_an_off_by_a_person_during_the_last_look_stays(build, caplog):
    """A silent board takes half a minute to ask."""
    switch = ports()
    wd = due(build(switch))
    asked = []

    def probe(board):
        if board == DEAD:
            asked.append(board)
            if len(asked) == 2:
                switch.off.add(DEAD.port)
            return silent(board)
        return ok(board)

    wd.probe = probe
    with caplog.at_level(logging.WARNING):
        wd.sweep()
    assert len(asked) == 2
    assert switch.log == []
    assert said(caplog, str(DEAD), "somebody switched the port off")


@pytest.mark.parametrize("settings", [{}, {"exclude": {2: frozenset({DEAD.port})}}])
def test_a_record_of_a_port_that_is_on_is_struck_out(build, tmp_path, settings):
    """The "off" never reached the switch, or the "on" was not read back. Kept,
    the record would undo a later "off" by a person."""
    switch = ports()
    wd = build(switch, probe=ok, **settings)
    wd.states[DEAD].switched_off = True
    wd.sweep()
    assert switch.log == []
    assert on_disk(tmp_path)[DEAD].switched_off is False
    switch.off.add(DEAD.port)
    wd.sweep()
    assert switch.off == {DEAD.port}


def test_a_port_that_cannot_be_read_is_not_taken_for_on(build, tmp_path):
    """Struck out on a lost answer, the record would leave our port off for good."""
    switch = ports()
    switch.off.add(DEAD.port)
    wd = build(switch, probe=ok)
    wd.states[DEAD].switched_off = True
    real, lost = switch.get_poe, [OSError("no answer")]

    def get_poe():
        if lost:
            raise lost.pop()
        return real()

    switch.get_poe = get_poe
    wd.sweep()
    assert lost == []
    assert switch.off == set()
    assert on_disk(tmp_path)[DEAD].switched_off is False


def test_a_dry_run_does_not_strike_the_record_or_call_the_port_off(build, caplog):
    wd = build(ports(), probe=ok)
    wd.states[DEAD].switched_off = True
    with caplog.at_level(logging.WARNING):
        wd.sweep(dry_run=True)
    assert wd.states[DEAD].switched_off is True
    assert not said(caplog, "was left off")


# -- the last look before the power is cut ----------------------------------


def lock(tmp_path):
    (tmp_path / "root/etc/nfsroot-watchdog").mkdir(exist_ok=True)
    (tmp_path / "root/etc/nfsroot-watchdog/update.lock").write_text(f"{int(time.time())} now x\n")


def test_a_board_that_came_back_since_the_sweep_is_left_alone(build, caplog):
    switch = ports()
    answers = iter([silent(DEAD), ok(DEAD)])
    wd = due(build(switch, probe=lambda b: next(answers) if b == DEAD else ok(b)))
    with caplog.at_level(logging.WARNING):
        assert wd.sweep().cycles == ((DEAD, Reason.UNREACHABLE),)
    assert switch.log == []
    assert said(caplog, str(DEAD), "left alone: it is not so any more")
    assert wd.states[DEAD].unanswered_cycles == 0


def test_a_camera_that_came_back_since_the_sweep_is_left_alone(build):
    switch = ports()
    wd = build(switch, probe=lambda b: ok(b, Camera.WORKING))
    wd.cycle(DEAD, Reason.CAMERA)
    assert switch.log == []
    wd.probe = lambda b: ok(b, Camera.NO_VIDEO)
    wd.cycle(DEAD, Reason.CAMERA)
    assert switch.log[0] == (DEAD.port, False)


@pytest.mark.parametrize("change,why", [
    (lambda s, p: s.off.add(DEAD.port), "somebody switched the port off"),
    (lambda s, p: s.detect.update({DEAD.port: PoEDetect.SEARCHING}), "gives no power any more"),
    (lambda s, p: lock(p), "is being updated"),
    (lambda s, p: setattr(s, "get_poe", lambda: 1 / 0), "the last look at it failed"),
])
def test_what_changed_since_the_sweep_keeps_the_power_as_it_is(build, tmp_path, caplog, change, why):
    switch = ports()
    wd = build(switch)
    change(switch, tmp_path)
    with caplog.at_level(logging.WARNING):
        wd.cycle(DEAD, Reason.UNREACHABLE)
    assert switch.log == []
    assert said(caplog, str(DEAD), "left alone", why)


def test_a_fault_that_went_away_by_itself_is_left_alone(build):
    switch = ports(faulted=True)
    wd = build(switch, probe=ok)
    snapshots, _ = wd.scan()
    switch.detect[FAULTED.port] = PoEDetect.DELIVERING  # a board works on it now
    assert wd.recover(snapshots) == 0
    assert switch.log == []


# -- a stop -----------------------------------------------------------------


def test_a_stop_in_the_dwell_finishes_that_cycle_and_starts_no_other(build, tmp_path):
    switch = ports()
    both = (DEAD, BOARDS[1])
    wd = build(switch, probe=lambda b: silent(b) if b in both else ok(b), cycle_concurrency=1)
    due(wd)
    due(wd, BOARDS[1])
    slept, waited = [], []

    def dwell(seconds):
        slept.append(seconds)
        wd._request_shutdown(15, None)

    wd.sleep = dwell
    wd.wait = waited.append
    assert len(wd.sweep().cycles) == 2
    assert slept == [30.0]
    assert switch.log == [(1, False), (1, True)]
    assert waited == []
    assert not any(s.switched_off for s in on_disk(tmp_path).values())


def test_a_stop_ends_the_wait_for_a_board_that_does_not_come_back(build):
    """The port is on by then. The wait would be a minute, and the clock of
    this test never gets there."""
    switch = ports()
    wd = due(build(switch))
    wd.poe_timeouts = PoeCycleTimeouts(5.0, 5.0, 0.0)
    polls = []

    def dwell(seconds):
        switch.detect[DEAD.port] = PoEDetect.SEARCHING

    def wait(seconds):
        polls.append(seconds)
        assert len(polls) < 10, "it goes on waiting"
        wd._request_shutdown(15, None)

    wd.sleep, wd.wait = dwell, wait
    wd.sweep()
    assert len(polls) == 1
    assert switch.off == set()


def test_a_stop_during_the_probes_makes_no_power_cycle(build):
    switch = ports()
    wd = due(build(switch))

    def probe(board):
        wd._request_shutdown(15, None)
        return silent(board)

    wd.probe = probe
    made = []
    wd.cycle = lambda board, reason: made.append(board)
    wd.sweep()
    assert made == []
    assert wd.states[DEAD].consecutive_failures == 5  # what they said was not counted


def test_a_stop_before_a_fault_is_cleared_leaves_the_port_alone(build):
    switch = ports(faulted=True)
    wd = build(switch, probe=ok)
    snapshots, _ = wd.scan()
    wd._shutdown = True
    wd.recover(snapshots)
    assert switch.log == []


# -- how much in one sweep, and what is said --------------------------------


def test_cleared_faults_use_up_the_sweeps_power_cycles(build, caplog):
    switch = ports(faulted=True)
    wd = due(build(switch, max_cycles_per_sweep=1))
    with caplog.at_level(logging.WARNING):
        d = wd.sweep()
    assert (d.cycles, d.waiting) == ((), ((DEAD, Reason.UNREACHABLE),))
    assert {port for port, _ in switch.log} == {FAULTED.port}
    assert said(caplog, str(DEAD), "waits for a later sweep")


def test_faults_over_the_limit_are_named(build, caplog):
    switch = ports(faulted=True)
    with caplog.at_level(logging.WARNING):
        build(switch, probe=ok, max_cycles_per_sweep=0).sweep()
    assert switch.log == []
    assert said(caplog, str(FAULTED), "not cleared in this sweep")


def test_a_board_of_ours_without_power_is_named_every_sweep(build, caplog):
    wd = build(ports(), probe=ok)
    wd.states[EMPTY] = BoardState(answered=True, unanswered_cycles=1)
    for _ in range(3):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            wd.sweep()
        assert said(caplog, "1 board(s) of ours without power")
        assert said(caplog, str(EMPTY), "the switch says: searching")


def test_nothing_but_a_dry_run_goes_beside_a_running_service(tmp_path, monkeypatch):
    (tmp_path / "root/etc").mkdir(parents=True)
    monkeypatch.setattr(Watchdog, "scan", lambda self: ([], 0))  # no port has a board
    config = tmp_path / "watchdog.yml"
    config.write_text(
        "switches_config: /s\npib_network: '10.21'\nssh_key: /k\n"
        f"known_hosts: /kh\nstate_dir: {tmp_path}\nnfs_root: {tmp_path}/root\nmode: ssh\n"
    )
    with memory.exclusive(str(tmp_path)):
        with pytest.raises(SystemExit, match="already running"):
            main(["--config", str(config), "--once"])
        assert main(["--config", str(config), "--once", "--dry-run"]) == 1  # no boards
