"""Health-driven cycles: the failure threshold, the boot grace, the breaker,
and the observe-only first sweep. No switch, no network, no real clock."""

import dataclasses

import pytest

from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.policy import BoardState, Camera, Observation, Reason, decide
from fleet_watchdog.switches import make_board

NOW = 1_000_000.0


def cfg(**overrides):
    base = WatchdogConfig(
        mode="ssh", switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh", state_dir="/sd", nfs_root="/nfs"
    )
    return dataclasses.replace(base, **overrides)


def boards(n, switch=2):
    return [make_board(switch, port, "10.21") for port in range(1, n + 1)]


def ok(board, uptime_s=3600.0):
    return Observation(board=board, ok=True, uptime_s=uptime_s, error=None)


def dead(board, error="timed out"):
    return Observation(board=board, ok=False, uptime_s=None, error=error)


def states(bs):
    return {b: BoardState(answered=True) for b in bs}


def test_one_failure_does_not_cycle():
    bs = boards(5)
    st = states(bs)
    d = decide([dead(bs[0])] + [ok(b) for b in bs[1:]], st, cfg(), NOW, first_sweep=False)
    assert d.cycles == ()
    assert st[bs[0]].consecutive_failures == 1


def test_two_consecutive_failures_cycle():
    bs = boards(5)
    st = states(bs)
    obs = [dead(bs[0])] + [ok(b) for b in bs[1:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(), NOW + 300, first_sweep=False)
    assert d.cycles == ((bs[0], Reason.UNREACHABLE),)
    assert st[bs[0]].consecutive_failures == 2


def test_a_success_resets_the_failure_count():
    bs = boards(5)
    st = states(bs)
    decide([dead(bs[0])] + [ok(b) for b in bs[1:]], st, cfg(), NOW, first_sweep=False)
    decide([ok(b) for b in bs], st, cfg(), NOW + 300, first_sweep=False)
    assert st[bs[0]].consecutive_failures == 0


def test_a_board_inside_its_boot_grace_is_not_cycled_again():
    bs = boards(5)
    st = states(bs)
    st[bs[0]].last_cycle = NOW - 100  # grace is 300 s
    obs = [dead(bs[0])] + [ok(b) for b in bs[1:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(), NOW, first_sweep=False)
    assert st[bs[0]].consecutive_failures == 2
    assert d.cycles == ()


def test_a_board_past_its_boot_grace_is_cycled_again():
    bs = boards(5)
    st = states(bs)
    st[bs[0]].last_cycle = NOW - 301
    obs = [dead(bs[0])] + [ok(b) for b in bs[1:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(), NOW, first_sweep=False)
    assert d.cycles == ((bs[0], Reason.UNREACHABLE),)


def test_the_first_sweep_cycles_nothing_but_still_counts():
    bs = boards(5)
    st = states(bs)
    obs = [dead(bs[0]), dead(bs[1])] + [ok(b) for b in bs[2:]]
    decide(obs, st, cfg(), NOW, first_sweep=True)
    d = decide(obs, st, cfg(), NOW + 300, first_sweep=True)
    assert d.cycles == ()
    assert st[bs[0]].consecutive_failures == 2


def test_one_sweep_makes_a_limited_number_of_power_cycles_and_names_the_rest():
    bs = boards(10)
    st = states(bs)
    obs = [dead(b) for b in bs[:5]] + [ok(b) for b in bs[5:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(), NOW + 300, first_sweep=False)
    assert d.cycles == tuple((b, Reason.UNREACHABLE) for b in bs[:4])
    assert d.waiting == ((bs[4], Reason.UNREACHABLE),)


def test_the_limit_covers_dead_boards_dark_cameras_and_cleared_faults_together():
    bs = boards(10)
    st = states(bs)
    st[bs[0]].consecutive_failures = 9
    for b in bs[1:4]:
        st[b].camera_failures = 9
    obs = [dead(bs[0])] + [dataclasses.replace(ok(b, 9e4), camera=Camera.NO_VIDEO) for b in bs[1:4]] + [
        dataclasses.replace(ok(b, 9e4), camera=Camera.WORKING) for b in bs[4:]]
    d = decide(obs, st, cfg(), NOW, first_sweep=False, spent=2)
    assert d.cycles == ((bs[0], Reason.UNREACHABLE), (bs[1], Reason.CAMERA))
    assert [b for b, _ in d.waiting] == bs[2:4]


def test_a_board_that_waited_goes_before_one_that_failed_later():
    bs = boards(10)
    st = states(bs)
    st[bs[4]].consecutive_failures = 5
    obs = [dead(b) for b in bs[:5]] + [ok(b) for b in bs[5:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(max_cycles_per_sweep=1), NOW, first_sweep=False)
    assert d.cycles == ((bs[4], Reason.UNREACHABLE),)


def test_the_breaker_trips_when_most_of_the_fleet_fails():
    bs = boards(10)
    st = states(bs)
    obs = [dead(b) for b in bs[:6]] + [ok(b) for b in bs[6:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(), NOW + 300, first_sweep=False)
    assert d.breaker_tripped is True
    assert d.cycles == ()
    assert d.failed == 6
    assert d.occupied == 10


def test_the_breaker_does_not_trip_at_exactly_half():
    bs = boards(10)
    st = states(bs)
    obs = [dead(b) for b in bs[:5]] + [ok(b) for b in bs[5:]]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(max_cycles_per_sweep=10), NOW + 300, first_sweep=False)
    assert d.breaker_tripped is False
    assert len(d.cycles) == 5


def test_the_count_floor_lets_a_small_site_recover_itself():
    """Two boards, both dead: the fraction test would trip, the floor of 3 saves it."""
    bs = boards(2)
    st = states(bs)
    obs = [dead(b) for b in bs]
    decide(obs, st, cfg(), NOW, first_sweep=False)
    d = decide(obs, st, cfg(), NOW + 300, first_sweep=False)
    assert d.breaker_tripped is False
    assert len(d.cycles) == 2


def test_the_counts_start_again_while_the_breaker_is_tripped():
    """Else the first sweep after the cause is gone restarts every board that
    is not back yet."""
    bs = boards(40)
    st = states(bs)
    for i in range(3):
        assert decide([dead(b) for b in bs], st, cfg(), NOW + 300 * i, first_sweep=False).breaker_tripped
    half_back = [ok(b, 60.0) for b in bs[:20]] + [dead(b) for b in bs[20:]]
    d = decide(half_back, st, cfg(), NOW + 900, first_sweep=False)
    assert (d.breaker_tripped, d.cycles) == (False, ())


def test_the_limits_of_the_breaker_hold_for_each_switch():
    """A small switch behind a broken trunk is less than half of the fleet."""
    first, second = boards(20, 1), boards(18, 2)
    st = states(first + second)
    obs = [dead(first[0])] + [ok(b) for b in first[1:]] + [dead(b) for b in second]
    for i in range(3):
        d = decide(obs, st, cfg(), NOW + 300 * i, first_sweep=False)
    assert d.held_switches == ((2, "18 of 18 boards do not answer or refuse our login"),)
    assert (d.breaker_tripped, d.unhealthy) == (False, None)
    assert d.cycles == ((first[0], Reason.UNREACHABLE),)  # the other switch goes on

    # and when its trunk is back, its boards start at nothing
    obs = [ok(b) for b in first + second[:15]] + [dead(b) for b in second[15:]]
    assert decide(obs, st, cfg(), NOW + 900, first_sweep=False).cycles == ()


def test_the_limits_for_cameras_hold_for_each_switch():
    first, second = boards(20, 1), boards(6, 2)
    def seen(b, camera):
        return dataclasses.replace(ok(b, 9e4), camera=camera)
    obs = [seen(b, Camera.WORKING) for b in first + second[4:]] + [seen(b, Camera.NO_VIDEO) for b in second[:4]]
    st = states(first + second)
    for i in range(6):
        d = decide(obs, st, cfg(), NOW + 300 * i, first_sweep=False)
        assert (d.camera_breaker, d.cycles) == (False, ())
    assert d.held_cameras == ((2, "4 of 6 cameras send no video"),)


def test_a_board_with_no_prior_state_is_tracked():
    bs = boards(3)
    st = {}
    decide([dead(b) for b in bs], st, cfg(), NOW, first_sweep=False)
    assert set(st) == set(bs)


def test_the_decision_counts_occupied_and_failed_boards():
    bs = boards(4)
    st = states(bs)
    obs = [ok(bs[0]), ok(bs[1]), dead(bs[2]), dead(bs[3])]
    d = decide(obs, st, cfg(), NOW, first_sweep=False)
    assert (d.occupied, d.failed) == (4, 2)


def test_a_board_that_works_is_never_cycled_however_long_it_has_been_up():
    """Putting devices back to their default state is another mechanism's job.
    This one restarts what does not work."""
    bs = boards(5)
    st = states(bs)
    obs = [ok(b, uptime_s=100 * 24 * 3600.0) for b in bs]
    for sweep in range(5):
        d = decide(obs, st, cfg(), NOW + 300 * sweep, first_sweep=False)
        assert d.cycles == ()


@pytest.mark.parametrize("threshold,expected", [(1, 1), (3, 0)])
def test_the_failure_threshold_is_configurable(threshold, expected):
    bs = boards(5)
    st = states(bs)
    obs = [dead(bs[0])] + [ok(b) for b in bs[1:]]
    d = decide(obs, st, cfg(fail_threshold=threshold), NOW, first_sweep=False)
    assert len(d.cycles) == expected
