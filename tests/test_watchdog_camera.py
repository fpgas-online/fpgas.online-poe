"""A board whose camera sends no video: when it is restarted, when it is not,
and what is said about it. No switch, no board, no network, no real clock."""

import dataclasses
import logging

import pytest
from netgear_switch import PoEDetect

from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.policy import BoardState, Camera, Decision, Observation, Reason, decide
from fleet_watchdog.service import Watchdog
from fleet_watchdog.switches import make_board
from tests.watchdog_fakes import FakeSwitch

NOW = 1_000_000.0
CFG = WatchdogConfig(
    mode="ssh", switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh", state_dir="/sd", nfs_root="/nfs",
    camera_fail_threshold=4, max_camera_cycles=2,
)
BOARDS = [make_board(2, port, "10.21") for port in range(1, 11)]


def seen(board, camera=Camera.WORKING, uptime_s=36000.0):
    return Observation(board=board, ok=True, uptime_s=uptime_s, error=None, camera=camera,
                       camera_detail="fpgas-cam.service activating")


def dead(board, internal=False):
    return Observation(board=board, ok=False, uptime_s=None, error="timed out", internal=internal)


def one_dark(camera=Camera.NO_VIDEO, uptime_s=36000.0):
    """The first board in the given state, every other camera working."""
    return [seen(BOARDS[0], camera, uptime_s), *[seen(b) for b in BOARDS[1:]]]


def ours(**kw):
    return {b: BoardState(answered=True, **kw) for b in BOARDS}


def sweeps(observations, states, count, cfg=CFG, start=0):
    """`count` sweeps that all see the same; the last one's decision."""
    for i in range(start, start + count):
        decision = decide(observations, states, cfg, NOW + 300 * i, first_sweep=False)
    return decision


# -- the rule ---------------------------------------------------------------


def test_a_dark_camera_restarts_its_board_at_its_own_longer_threshold():
    st = {}
    assert sweeps(one_dark(), st, 3).cycles == ()  # fail_threshold is 2
    d = sweeps(one_dark(), st, 1, start=3)
    assert d.cycles == ((BOARDS[0], Reason.CAMERA),)


def test_a_dark_camera_is_not_a_board_that_does_not_answer():
    st = {}
    d = sweeps(one_dark(), st, 4)
    assert (d.occupied, d.failed, d.cameras, d.dark) == (10, 0, 10, (BOARDS[0],))
    assert st[BOARDS[0]].consecutive_failures == 0


@pytest.mark.parametrize("camera", [Camera.WORKING, Camera.NONE, Camera.NO_PACKAGE])
def test_every_other_camera_state_is_healthy(camera):
    d = sweeps(one_dark(camera), {}, 10)
    assert d.cycles == ()
    assert d.dark == ()


def test_a_camera_that_comes_back_starts_the_count_again():
    st = {}
    sweeps(one_dark(), st, 3)
    sweeps(one_dark(Camera.WORKING), st, 1, start=3)
    assert sweeps(one_dark(), st, 3, start=4).cycles == ()


def test_a_board_that_has_just_booted_is_not_judged_on_its_camera():
    """Somebody reset the board after three dark sweeps: what is seen next is
    a camera that is starting, not a fourth failure."""
    st = {}
    sweeps(one_dark(), st, 3)
    assert sweeps(one_dark(uptime_s=120.0), st, 1, start=3).cycles == ()
    assert sweeps(one_dark(), st, 3, start=4).cycles == ()


def test_a_board_inside_its_boot_grace_is_not_judged_on_its_camera():
    st = {BOARDS[0]: BoardState(camera_failures=9, last_cycle=NOW - 100)}
    assert sweeps(one_dark(), st, 1).cycles == ()
    assert st[BOARDS[0]].camera_failures == 0


def test_the_first_sweep_restarts_no_board_for_its_camera():
    st = {BOARDS[0]: BoardState(camera_failures=9)}
    assert decide(one_dark(), st, CFG, NOW, first_sweep=True).cycles == ()


# -- a camera that stays dead -----------------------------------------------


def test_a_camera_that_stays_dark_is_given_up_and_reported_every_sweep():
    st = {BOARDS[0]: BoardState(camera_cycles=2)}
    sweeps(one_dark(), st, 3)
    for i in range(3):
        d = sweeps(one_dark(), st, 1, start=3 + i)
        assert d.cycles == ()
        [(board, why)] = d.attention
        assert board == BOARDS[0]
        assert "2 power cycles" in why


def test_video_gives_the_board_its_power_cycles_back():
    st = {BOARDS[0]: BoardState(camera_cycles=2)}
    sweeps(one_dark(Camera.WORKING), st, 1)
    assert st[BOARDS[0]].camera_cycles == 0


def test_a_camera_that_is_not_found_does_not_give_them_back():
    """Else one that is dark and absent in turn would be cycled for ever."""
    st = {BOARDS[0]: BoardState(camera_cycles=2)}
    sweeps(one_dark(Camera.NONE), st, 1)
    assert st[BOARDS[0]].camera_cycles == 2


def test_each_reason_uses_up_its_own_power_cycles(monkeypatch, tmp_path):
    monkeypatch.setattr("fleet_watchdog.service.cycle_port", lambda *a, **k: None)
    (tmp_path / "etc").mkdir()
    wd = watchdog({}, state_dir=str(tmp_path), nfs_root=str(tmp_path))
    monkeypatch.setattr(wd, "switch", lambda index: FakeSwitch({1: PoEDetect.DELIVERING}))
    state = wd.states.setdefault(BOARDS[0], BoardState())
    wd.probe = dead
    wd.run_cycles(Decision(cycles=((BOARDS[0], Reason.UNREACHABLE),)))
    assert (state.unanswered_cycles, state.camera_cycles) == (1, 0)
    wd.probe = lambda b: seen(b, Camera.NO_VIDEO)
    wd.run_cycles(Decision(cycles=((BOARDS[0], Reason.CAMERA),)))
    assert (state.unanswered_cycles, state.camera_cycles) == (1, 1)


# -- the breaker for cameras ------------------------------------------------


def most_dark(dark, total):
    """`dark` of `total` cameras send nothing; the other boards have none."""
    return (
        [seen(b, Camera.NO_VIDEO) for b in BOARDS[:dark]]
        + [seen(b) for b in BOARDS[dark:total]]
        + [seen(b, Camera.NONE) for b in BOARDS[total:]]
    )


@pytest.mark.parametrize("dark,total,holds", [
    (4, 4, True),  # 4 of 10 boards, but every camera
    (4, 6, True),
    (3, 6, False),
    (2, 2, True),  # under breaker_min_failures, but every camera
    (2, 3, False),
    (1, 1, False),  # one camera alone tells nothing about the stream server
])
def test_the_camera_breaker_is_judged_on_boards_that_have_a_camera(dark, total, holds):
    d = sweeps(most_dark(dark, total), {}, 10)
    assert d.camera_breaker is holds
    assert len(d.cycles) == (0 if holds else dark)


def test_the_camera_breaker_does_not_stop_the_rest_of_the_service():
    """The stream server being down is no reason to leave dead boards dead, or
    to exit: no restart of this service can repair it."""
    obs = [*most_dark(4, 4)[:9], dead(BOARDS[9])]
    d = sweeps(obs, ours(), 2)
    assert d.camera_breaker is True
    assert d.cycles == ((BOARDS[9], Reason.UNREACHABLE),)
    assert d.unhealthy is None
    assert d.breaker_tripped is False


def test_an_outage_of_the_stream_server_is_not_held_against_the_boards():
    """When it returns the cameras come back one by one. Those still starting
    must not be at their threshold already."""
    st = {}
    sweeps(most_dark(10, 10), st, 10)
    assert sweeps(most_dark(3, 10), st, 3, start=10).cycles == ()
    assert len(sweeps(most_dark(3, 10), st, 1, start=13).cycles) == 3


def test_boards_that_have_just_booted_do_not_trip_the_camera_breaker():
    """After a power cut every camera is still starting."""
    d = sweeps([seen(b, Camera.NO_VIDEO, uptime_s=100.0) for b in BOARDS], {}, 1)
    assert d.camera_breaker is False
    assert d.cameras == 0


def test_the_breaker_for_boards_also_holds_restarts_for_cameras():
    st = ours(camera_failures=9)
    obs = [seen(BOARDS[0], Camera.NO_VIDEO), *[seen(b) for b in BOARDS[1:4]], *[dead(b) for b in BOARDS[4:]]]
    d = sweeps(obs, st, 1)
    assert d.breaker_tripped is True
    assert d.cycles == ()


def test_a_camera_that_was_given_up_is_no_evidence_against_the_stream_server():
    """Two cameras, one known to be dead. When the other goes dark as well it
    is judged alone, and restarted."""
    st = {BOARDS[0]: BoardState(camera_cycles=2)}
    d = sweeps(most_dark(2, 2), st, 4)
    assert d.camera_breaker is False
    assert (d.cameras, d.dark) == (1, (BOARDS[1],))
    assert d.cycles == ((BOARDS[1], Reason.CAMERA),)


def test_a_camera_that_was_given_up_does_not_hide_an_outage_either():
    """It is not a camera that works: counted as one board of three it would
    make two dark ones look like a minority that is not all."""
    st = {BOARDS[0]: BoardState(camera_cycles=2)}
    d = sweeps(most_dark(3, 3), st, 1)
    assert d.camera_breaker is True
    assert (d.cameras, len(d.dark)) == (2, 2)


# -- a state that could not be read -----------------------------------------


def test_probe_errors_of_our_own_do_not_count_towards_a_restart():
    """They say nothing about the board. Counted, one lost ssh login after a
    run of them would restart a board that had failed once."""
    st = ours()
    rest = [seen(b) for b in BOARDS[1:]]
    sweeps([dead(BOARDS[0], internal=True), *rest], st, 5)
    assert sweeps([dead(BOARDS[0]), *rest], st, 1, start=5).cycles == ()
    assert len(sweeps([dead(BOARDS[0]), *rest], st, 1, start=6).cycles) == 1


# -- what the journal says --------------------------------------------------


def watchdog(states, **overrides):
    wd = Watchdog(dataclasses.replace(CFG, **overrides), probe=lambda b: None,
                  sleep=lambda s: None, clock=lambda: NOW)
    wd.states = states
    return wd


def journal(observations, states, caplog, level=logging.INFO):
    wd = watchdog(states)
    decision = decide(observations, wd.states, wd.cfg, NOW, first_sweep=False)
    caplog.clear()
    with caplog.at_level(level):
        wd.log_sweep(decision, observations, [])
    return caplog.records


def test_a_dark_camera_is_named_with_its_count_and_the_units_state(caplog):
    messages = [r.message for r in journal(one_dark(), {}, caplog)]
    [line] = [m for m in messages if "pi-sw2-p1 " in m]
    assert "no video (1 consecutive, cycles at 4)" in line
    assert "fpgas-cam.service activating" in line
    assert any("cameras=10 no_video=1" in m for m in messages)


def test_a_board_that_has_just_booted_is_not_called_a_failure(caplog):
    messages = [r.message for r in journal(one_dark(uptime_s=60.0), {}, caplog)]
    [line] = [m for m in messages if "pi-sw2-p1 " in m]
    assert "has just started" in line


def test_a_camera_that_was_given_up_is_an_error_in_the_journal(caplog):
    records = journal(one_dark(), {BOARDS[0]: BoardState(camera_cycles=2, camera_failures=9)}, caplog)
    assert any(r.levelno == logging.ERROR and "pi-sw2-p1 " in r.message for r in records)


def test_the_camera_breaker_is_one_error_that_names_the_boards(caplog):
    records = journal(most_dark(4, 4), {}, caplog, logging.WARNING)
    [line] = [r.message for r in records]
    assert "4 of 4" in line
    assert "stream server" in line
    assert "sw2/p1, sw2/p2, sw2/p3, sw2/p4" in line
