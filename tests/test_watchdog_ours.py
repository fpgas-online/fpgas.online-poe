"""Only a board of ours is restarted, and not for ever. No switch, no board,
no network, no real clock."""

import dataclasses
import logging

import pytest

from fleet_watchdog import memory
from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.memory import MemoryUnusable
from fleet_watchdog.policy import BoardState, Camera, Observation, Reason, decide
from fleet_watchdog.service import Watchdog
from fleet_watchdog.switches import PortSnapshot, make_board

NOW = 1_000_000.0
CFG = WatchdogConfig(
    switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh", state_dir="/sd",
)
BOARDS = [make_board(2, port, "10.21") for port in range(1, 11)]
FIRST = BOARDS[0]


def ok(board, camera=Camera.NONE):
    return Observation(board=board, ok=True, uptime_s=36000.0, error=None, camera=camera)


def silent(board):
    return Observation(board=board, ok=False, uptime_s=None, error="timed out")


def unreadable(board):
    """It sent its uptime, but not the state of its camera."""
    return Observation(board=board, ok=False, uptime_s=36000.0, error="probe raised", internal=True)


def rest():
    return [ok(b) for b in BOARDS[1:]]


def sweeps(observations, states, count, start=0, cfg=CFG):
    for i in range(start, start + count):
        decision = decide(observations, states, cfg, NOW + 300 * i, first_sweep=False)
    return decision


# -- whose board is it ------------------------------------------------------


def test_a_port_that_never_answered_is_never_restarted_and_reported_every_sweep():
    st = {}
    for i in range(20):
        d = sweeps([silent(FIRST), *rest()], st, 1, start=i)
        assert d.cycles == ()
        [(board, why)] = d.strangers
        assert board == FIRST
        assert "never worked" in why
        assert "timed out" in why


@pytest.mark.parametrize("answer", [ok, unreadable])
def test_a_port_is_ours_once_a_login_has_worked(answer):
    st = {}
    sweeps([answer(FIRST), *rest()], st, 1)
    d = sweeps([silent(FIRST), *rest()], st, 2, start=1)
    assert d.cycles == ((FIRST, Reason.UNREACHABLE),)
    assert d.strangers == ()


def test_ports_that_never_answered_do_not_count_in_the_breaker():
    """Neither as failures, nor in the number the failures are compared with."""
    ours = {b: BoardState(answered=True) for b in BOARDS[:4]}
    d = sweeps([silent(BOARDS[0]), *[ok(b) for b in BOARDS[1:4]], *[silent(b) for b in BOARDS[4:]]], ours, 2)
    assert d.breaker_tripped is False
    assert d.cycles == ((BOARDS[0], Reason.UNREACHABLE),)
    assert (d.ours, d.failed) == (4, 1)

    ours = {b: BoardState(answered=True) for b in BOARDS[:4]}
    d = sweeps([*[silent(b) for b in BOARDS[:3]], ok(BOARDS[3]), *[silent(b) for b in BOARDS[4:]]], ours, 2)
    assert d.breaker_tripped is True
    assert "3 of 4" in d.unhealthy


def test_a_sweep_in_which_nothing_is_ours_is_unhealthy_and_still_names_the_ports():
    """A first look with a key that no board accepts."""
    d = decide([silent(b) for b in BOARDS], {}, CFG, NOW, first_sweep=True)
    assert "none of the 10" in d.unhealthy
    assert [b for b, _ in d.strangers] == BOARDS


# -- giving up --------------------------------------------------------------


def test_a_board_is_given_up_after_its_power_cycles():
    st = {b: BoardState(answered=True) for b in BOARDS}
    st[FIRST].unanswered_cycles = 2
    assert sweeps([silent(FIRST), *rest()], st, 2).cycles == ((FIRST, Reason.UNREACHABLE),)

    st[FIRST].unanswered_cycles = 3
    d = sweeps([silent(FIRST), *rest()], st, 1, start=2)
    assert d.cycles == ()
    [(board, why)] = d.attention
    assert board == FIRST
    assert "3 power cycles" in why

    for i in range(3, 6):
        d = sweeps([silent(FIRST), *rest()], st, 1, start=i)
        assert (d.cycles, d.attention, d.failed) == ((), (), 0)
        [(board, why)] = d.strangers
        assert "given up after 3 power cycles" in why


def test_a_board_that_was_given_up_is_ours_again_when_a_login_works():
    st = {FIRST: BoardState(unanswered_cycles=3)}
    sweeps([ok(FIRST), *rest()], st, 1)
    assert (st[FIRST].answered, st[FIRST].unanswered_cycles) == (True, 0)
    assert sweeps([silent(FIRST), *rest()], st, 2, start=1).cycles == ((FIRST, Reason.UNREACHABLE),)


def test_a_board_is_not_given_up_under_the_breaker_or_on_the_first_sweep():
    exhausted = {b: BoardState(answered=True, unanswered_cycles=3, consecutive_failures=9) for b in BOARDS}
    assert decide([silent(b) for b in BOARDS], exhausted, CFG, NOW, first_sweep=False).breaker_tripped
    decide([silent(FIRST), *rest()], exhausted, CFG, NOW, first_sweep=True)
    assert exhausted[FIRST].answered is True


def test_a_board_is_given_up_only_when_its_last_power_cycle_had_time_to_help():
    st = {FIRST: BoardState(answered=True, unanswered_cycles=3, consecutive_failures=9, last_cycle=NOW - 100)}
    sweeps([silent(FIRST), *rest()], st, 1)
    assert st[FIRST].answered is True


# -- the memory, as the service uses it -------------------------------------


@pytest.fixture()
def service(tmp_path, monkeypatch):
    """A service over BOARDS whose answers a test sets; `cycled` is what it did."""
    monkeypatch.setattr("fleet_watchdog.service.cycle_port", lambda *a, **k: None)

    class Service(Watchdog):
        answers = {b: ok(b) for b in BOARDS}

        def __init__(self, state_dir=tmp_path):
            self.now = NOW
            super().__init__(
                dataclasses.replace(CFG, state_dir=str(state_dir)),
                probe=lambda b: self.answers[b], sleep=lambda s: None, clock=lambda: self.now,
            )

        def switch(self, index):
            return None

        def scan(self):
            return [PortSnapshot(board=b, detect=DELIVERING, admin_enabled=True, link_enabled=True,
                                 power_mw=None) for b in BOARDS], 0

        def sweep(self, dry_run=False):
            self.now += 301
            return super().sweep(dry_run=dry_run)

    from netgear_switch import PoEDetect
    DELIVERING = PoEDetect.DELIVERING
    return Service


def test_a_restart_of_the_service_does_not_forget_whose_board_it_is(service):
    service().sweep()
    service.answers = {**service.answers, FIRST: silent(FIRST)}
    wd = service()
    wd.sweep()
    assert wd.sweep().cycles == ((FIRST, Reason.UNREACHABLE),)


def test_a_restart_of_the_service_gives_no_power_cycles_back(service):
    """Two boards, one silent and one with a dark camera, and a service that is
    started again after every few sweeps."""
    service().sweep()
    service.answers = {**service.answers, **{b: ok(b, Camera.WORKING) for b in BOARDS},
                       FIRST: silent(FIRST), BOARDS[1]: ok(BOARDS[1], Camera.NO_VIDEO)}
    done = []
    for _ in range(8):
        wd = service()
        for _ in range(5):
            done += wd.sweep().cycles
    assert done.count((FIRST, Reason.UNREACHABLE)) == 3
    assert done.count((BOARDS[1], Reason.CAMERA)) == 2


def test_a_power_cycle_is_remembered_before_it_is_made(service, tmp_path, monkeypatch):
    """Else a service that dies in the middle of one has it for free."""
    seen = []
    monkeypatch.setattr("fleet_watchdog.service.cycle_port", lambda *a, **k: seen.append(
        memory.load(str(tmp_path), "10.21")[FIRST].unanswered_cycles))
    wd = service()
    wd.sweep()
    service.answers = {**service.answers, FIRST: silent(FIRST)}
    wd.sweep()
    wd.sweep()
    assert seen == [1]


def test_a_dry_run_needs_no_directory_and_makes_none(service, tmp_path, caplog):
    service.answers = {**service.answers, FIRST: silent(FIRST)}
    with caplog.at_level(logging.WARNING):
        d = service(tmp_path / "absent").sweep(dry_run=True)
    assert d.unhealthy is None
    assert not (tmp_path / "absent").exists()
    assert any("pi-sw2-p1 " in r.message and "never worked" in r.message for r in caplog.records)


def test_a_dry_run_leaves_the_memory_as_it_is(service, tmp_path):
    service().sweep()
    before = (tmp_path / memory.FILE_NAME).read_text()
    service.answers = {b: silent(b) for b in BOARDS}
    for _ in range(3):
        service().sweep(dry_run=True)
    assert (tmp_path / memory.FILE_NAME).read_text() == before


def test_a_service_that_cannot_write_its_memory_stops_before_it_does_anything(service, tmp_path, caplog):
    wd = service(tmp_path / "absent")
    wd.probe = lambda b: pytest.fail("it went on to look at the boards")
    with pytest.raises(MemoryUnusable):
        wd.sweep()
    assert wd.run() == 1
    assert any("cannot write" in (r.exc_text or "") for r in caplog.records)


def test_the_summary_counts_the_boards_that_are_ours(service, caplog):
    service.answers = {**service.answers, FIRST: silent(FIRST)}
    with caplog.at_level(logging.INFO):
        service().sweep()
    assert any("occupied=10 ours=9 ok=9 failed=0 strangers=1" in r.message for r in caplog.records)
