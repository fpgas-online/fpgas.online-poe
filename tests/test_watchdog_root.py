"""While the boards' root is updated and after it: what is left alone, and what
is said. No switch, no board, no network."""

import dataclasses
import logging
import os

import pytest
from netgear_switch import PoEDetect
from netgear_switch.snmp_write import PoeCycleTimeouts

from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.policy import BoardState, Camera, Observation, Reason, decide
from fleet_watchdog.root import Root, RootUnusable, read_root
from fleet_watchdog.switches import make_board
from tests.watchdog_fakes import FakeSwitch, FakeSwitchWatchdog

WALL = 1_800_000_000
DAY = 24 * 3600
CFG = WatchdogConfig(
    mode="ssh", switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh", state_dir="/sd", nfs_root="/nfs",
)
BOARDS = [make_board(2, port, "10.21") for port in range(1, 7)]
OLD = BOARDS[0]


@pytest.fixture()
def root(tmp_path):
    """Writes the protocol's files into a root; returns its path."""
    (tmp_path / "root/etc/nfsroot-watchdog").mkdir(parents=True)

    def write(**files):
        for name, text in files.items():
            (tmp_path / "root/etc/nfsroot-watchdog" / name.replace("_", ".")).write_text(text)
        return str(tmp_path / "root")

    return write


def line(age):
    return f"{WALL - age} 2027-01-15T08:00:00+00:00 rebuild\n"


# -- reading the files ------------------------------------------------------


def test_a_root_that_was_never_updated_is_normal(root, tmp_path):
    assert read_root(root(), WALL, 3600) == Root()
    (tmp_path / "bare/etc").mkdir(parents=True)
    assert read_root(str(tmp_path / "bare"), WALL, 3600) == Root()


def test_what_is_not_a_root_is_refused(tmp_path):
    (tmp_path / "parent/root/etc").mkdir(parents=True)
    (tmp_path / "file").write_text("")
    for path in ("absent", "file", "parent"):
        with pytest.raises(RootUnusable, match=f"nfs_root: .*{path} is not the directory"):
            read_root(str(tmp_path / path), WALL, 3600)


def test_a_lock_holds_everything(root):
    got = read_root(root(update_lock=line(60), generation=line(DAY)), WALL, 3600)
    assert "is being updated" in got.hold and "rebuild" in got.hold
    assert got.alarm is False


def test_a_lock_older_than_a_day_still_holds_and_is_an_alarm(root):
    assert read_root(root(update_lock=line(DAY - 60)), WALL, 3600).alarm is False
    got = read_root(root(update_lock=line(DAY + 60)), WALL, 3600)
    assert got.alarm is True
    assert "stuck" in got.hold


@pytest.mark.parametrize("text", ["", "soon\n", "-5 x\n"])
def test_a_lock_or_a_marker_that_says_nothing_holds_too(root, text, tmp_path):
    got = read_root(root(generation=text), WALL, 3600)
    assert got.hold and got.alarm
    got = read_root(root(update_lock=text), WALL, 3600)
    assert got.hold and got.alarm and "24 hours" not in got.hold


@pytest.mark.parametrize("name", ["update.lock", "generation"])
def test_a_file_that_cannot_be_read_is_not_a_file_that_is_absent(root, tmp_path, name):
    (tmp_path / "root/etc/nfsroot-watchdog" / name).mkdir(parents=True)
    got = read_root(root(), WALL, 3600)
    assert got.hold and got.alarm


def test_the_hold_after_an_update_ends(root):
    got = read_root(root(generation=line(3599)), WALL, 3600)
    assert "reboot themselves" in got.hold
    assert got.alarm is False
    assert read_root(root(generation=line(3600)), WALL, 3600) == Root(generation=WALL - 3600)
    assert read_root(root(generation=line(3600)), WALL, 7200).hold


def test_a_marker_from_the_future_holds_and_is_an_alarm(root):
    assert read_root(root(generation=line(-200)), WALL, 3600).alarm is False
    got = read_root(root(generation=line(-DAY)), WALL, 3600)
    assert got.hold and got.alarm


def test_the_inhibit_file_is_seen_even_when_empty(root):
    assert read_root(root(inhibit=""), WALL, 3600) == Root(inhibited=True)


# -- what is decided --------------------------------------------------------


def ok(board, camera=Camera.NONE, started=WALL - 600):
    return Observation(board=board, ok=True, uptime_s=600.0, error=None, camera=camera, started=started)


def silent(board):
    return Observation(board=board, ok=False, uptime_s=None, error="timed out")


def refusing(board):
    return Observation(board=board, ok=False, uptime_s=None, error="Permission denied (publickey).", refused=True)


def ours(started=WALL - 600, **kw):
    return {b: BoardState(answered=True, started=started, **kw) for b in BOARDS}


def rest():
    return [ok(b) for b in BOARDS[1:]]


HOLD = Root(hold="the boards' root is being updated")


def test_nothing_is_restarted_in_a_hold_and_the_counts_start_again():
    st = ours(consecutive_failures=9, camera_failures=9)
    dark = dataclasses.replace(ok(BOARDS[1], Camera.NO_VIDEO), uptime_s=9e4)
    seen = [silent(OLD), dark, *[ok(b) for b in BOARDS[2:]]]
    for _ in range(5):
        d = decide(seen, st, CFG, 0.0, first_sweep=False, root=HOLD)
        assert (d.cycles, d.waiting, d.hold) == ((), (), HOLD.hold)
    d = decide(seen, st, CFG, 0.0, first_sweep=False)
    assert d.cycles == ()
    assert st[OLD].consecutive_failures == 1


def test_a_whole_fleet_that_refuses_in_a_hold_is_not_an_unhealthy_service():
    d = decide([refusing(b) for b in BOARDS], ours(), CFG, 0.0, first_sweep=False, root=HOLD)
    assert (d.unhealthy, d.breaker_tripped, d.cycles) == (None, False, ())


@pytest.mark.parametrize("inhibited", [False, True])
def test_a_board_on_the_old_root_that_refuses_is_reported_and_never_restarted(inhibited):
    marker = Root(generation=WALL - 3 * 3600, inhibited=inhibited)
    st = ours()
    st[OLD].started = WALL - DAY
    for _ in range(20):
        d = decide([refusing(OLD), *rest()], st, CFG, 0.0, first_sweep=False, root=marker)
        assert (d.cycles, d.failed, d.attention) == ((), 0, ())
        [(board, why)] = d.stale
        assert board == OLD
        assert "Permission denied" in why
        assert ("inhibit" in why) is inhibited


@pytest.mark.parametrize("started", [WALL - DAY, WALL - 600])
def test_many_boards_that_refuse_or_are_held_are_a_fault_of_the_service(started):
    """An update of the root that breaks our key must not look healthy."""
    st = ours(started=started)
    marker = Root(generation=WALL - 7200)
    d = decide([refusing(b) for b in BOARDS], st, CFG, 0.0, first_sweep=False, root=marker)
    assert "6 of 6" in d.unhealthy
    assert (d.breaker_tripped, d.cycles, len(d.stale)) == (True, (), 6)
    half = [refusing(b) for b in BOARDS[:3]] + [ok(b) for b in BOARDS[3:]]
    assert decide(half, st, CFG, 0.0, first_sweep=False, root=marker).unhealthy is None


def test_silent_and_refusing_boards_count_together():
    st = ours(consecutive_failures=9)
    seen = [silent(b) for b in BOARDS[:2]] + [refusing(b) for b in BOARDS[2:4]] + [ok(b) for b in BOARDS[4:]]
    d = decide(seen, st, CFG, 0.0, first_sweep=False)
    assert "4 of 6" in d.unhealthy
    assert d.cycles == ()


def test_refusing_boards_count_in_the_limits_of_their_switch():
    other = [make_board(1, port, "10.21") for port in range(1, 21)]
    st = {**ours(consecutive_failures=9), **{b: BoardState(answered=True) for b in other}}
    seen = [silent(b) for b in BOARDS[:2]] + [refusing(b) for b in BOARDS[2:]] + [ok(b) for b in other]
    d = decide(seen, st, CFG, 0.0, first_sweep=False)
    assert d.held_switches == ((2, "6 of 6 boards do not answer or refuse our login"),)
    assert (d.cycles, d.unhealthy) == ((), None)


def test_a_board_on_the_old_root_whose_camera_cannot_be_read_is_held():
    st = ours()
    seen = Observation(board=OLD, ok=False, uptime_s=float(DAY), started=WALL - DAY, error="odd state", internal=True)
    d = decide([seen, *rest()], st, CFG, 0.0, first_sweep=False, root=Root(generation=WALL - 7200))
    [(board, why)] = d.stale
    assert board == OLD and "odd state" in why
    assert (d.failed, d.cycles) == (0, ())
    d = decide([seen, *rest()], st, CFG, 0.0, first_sweep=False, root=Root(generation=WALL - 2 * DAY))
    assert (d.stale, d.failed) == ((), 1)  # the present root: a fault of our own


def test_a_board_on_the_old_root_whose_camera_went_dark_is_not_restarted():
    st = ours()
    seen = dataclasses.replace(ok(OLD, Camera.NO_VIDEO, started=WALL - DAY), uptime_s=float(DAY))
    others = [ok(b, Camera.WORKING) for b in BOARDS[1:]]
    for _ in range(10):
        d = decide([seen, *others], st, CFG, 0.0, first_sweep=False, root=Root(generation=WALL - 7200))
        assert d.cycles == ()
    assert [b for b, _ in d.stale] == [OLD]


def test_a_board_on_the_old_root_that_is_silent_is_restarted():
    st = ours()
    st[OLD].started = WALL - DAY
    for _ in range(2):
        d = decide([silent(OLD), *rest()], st, CFG, 0.0, first_sweep=False, root=Root(generation=WALL - 7200))
    assert d.cycles == ((OLD, Reason.UNREACHABLE),)
    assert d.stale == ()


@pytest.mark.parametrize("marker", [Root(), Root(generation=WALL - 7200)])
def test_a_board_that_refuses_our_login_runs_and_is_never_restarted(marker):
    """Whatever root it has: an update can also be published without a marker."""
    st = ours()
    for _ in range(20):
        d = decide([refusing(OLD), *rest()], st, CFG, 0.0, first_sweep=False, root=marker)
        assert (d.cycles, d.waiting, d.failed, d.attention, d.unhealthy) == ((), (), 0, (), None)
        [(board, why)] = d.stale
        assert board == OLD and "Permission denied" in why and "last update" not in why


def test_a_board_that_refuses_in_between_is_not_silent_twice_in_a_row():
    st = ours()
    for seen in silent, refusing, silent:
        assert decide([seen(OLD), *rest()], st, CFG, 0.0, first_sweep=False).cycles == ()
    d = decide([silent(OLD), *rest()], st, CFG, 0.0, first_sweep=False)
    assert d.cycles == ((OLD, Reason.UNREACHABLE),)


def test_a_boards_start_is_remembered_once_and_not_rewritten_each_sweep():
    st = {}
    decide([ok(OLD, started=WALL + 0.7)], st, CFG, 0.0, first_sweep=True)
    assert st[OLD].started == WALL
    decide([ok(OLD, started=WALL + 1.4)], st, CFG, 0.0, first_sweep=True)
    assert st[OLD].started == WALL
    decide([ok(OLD, started=WALL + 300.0)], st, CFG, 0.0, first_sweep=True)
    assert st[OLD].started == WALL + 300


def test_a_machine_with_another_host_key_is_not_ours_to_restart():
    st = ours(consecutive_failures=9)
    other = Observation(board=OLD, ok=False, uptime_s=None, error="Host key verification failed.", foreign=True)
    for _ in range(5):
        d = decide([other, *rest()], st, CFG, 0.0, first_sweep=False)
        assert (d.cycles, d.failed) == ((), 0)
    [(board, why)] = d.strangers
    assert board == OLD and "host key" in why


# -- the service ------------------------------------------------------------


@pytest.fixture()
def service(root, tmp_path):
    switch = FakeSwitch({b.port: PoEDetect.DELIVERING for b in BOARDS})
    switch.detect[6] = PoEDetect.FAULT
    wd = FakeSwitchWatchdog(
        dataclasses.replace(CFG, state_dir=str(tmp_path), nfs_root=root()), {2: switch}, BOARDS,
        probe=lambda b: silent(b) if b == OLD else dataclasses.replace(ok(b), uptime_s=DAY),
        sleep=lambda s: None, clock=lambda: 1e6, wall=lambda: WALL,
        poe_timeouts=PoeCycleTimeouts(0.0, 0.0, 0.0),
    )
    wd.states = ours(consecutive_failures=9)
    wd.first_sweep = False
    return wd


def test_not_even_a_fault_is_cleared_during_an_update(service, root, caplog):
    root(update_lock=line(60))
    for _ in range(3):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            service.sweep()
        [held] = [r for r in caplog.records if r.message.startswith("restarting nothing")]
        assert held.levelno == logging.WARNING
    assert service.fake[2].log == []


def test_a_dry_run_during_an_update_does_not_propose_to_clear_a_fault(service, root, caplog):
    root(update_lock=line(60))
    with caplog.at_level(logging.WARNING):
        service.sweep(dry_run=True)
    said = [r.message for r in caplog.records if "PoE fault" in r.message]
    assert len(said) == 1 and "not cleared in this sweep: the boards' root is being updated" in said[0]


def test_an_update_that_is_stuck_is_an_error_line(service, root, caplog):
    root(update_lock=line(DAY + 60))
    with caplog.at_level(logging.WARNING):
        service.sweep()
    [held] = [r for r in caplog.records if r.message.startswith("restarting nothing")]
    assert held.levelno == logging.ERROR
    assert service.fake[2].log == []


def test_an_update_that_begins_during_the_probes_holds_too(service, root):
    service.fake[2].detect[6] = PoEDetect.SEARCHING
    probe = service.probe
    service.probe = lambda b: (root(update_lock=line(0)), probe(b))[1]
    d = service.sweep()
    assert d.hold and d.cycles == ()
    assert service.fake[2].log == []


def test_the_start_of_a_board_is_its_uptime_before_now(service):
    service.sweep()
    assert service.states[BOARDS[1]].started == WALL - DAY


def test_a_board_this_service_restarted_runs_the_present_root(service, root):
    """Else its camera would never be looked at again."""
    root(generation=line(7200))
    service.states[OLD].started = WALL - DAY
    service.sweep()
    assert (OLD.port, False) in service.fake[2].log
    assert service.states[OLD].started == WALL


def test_a_board_that_refuses_at_the_last_look_is_left_alone(service):
    service.probe = refusing
    service.cycle(OLD, Reason.UNREACHABLE)
    assert service.fake[2].log == []


def test_boards_that_refuse_are_named_every_sweep(service, root, caplog):
    """One line each; one line for all where most of them do, or in a hold."""
    def messages():
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            service.sweep()
        return [r.message for r in caplog.records if "sw2/p3" in r.message]

    service.fake[2].detect[6] = PoEDetect.DELIVERING
    few = BOARDS[2:4]
    service.probe = lambda b: refusing(b) if b in few else ok(b)
    for _ in range(3):
        [one] = messages()
        assert "Permission denied" in one and "sw2/p4" not in one
    service.probe = refusing
    for _ in range(3):
        [one] = messages()
        assert "sw2/p4" in one
    root(update_lock=line(60))
    [one] = messages()
    assert "sw2/p4" in one


def test_the_service_stops_without_the_boards_root(service, tmp_path, caplog):
    service.cfg = dataclasses.replace(service.cfg, nfs_root=str(tmp_path / "absent"))
    with caplog.at_level(logging.ERROR):
        assert service.run() == 1
    assert any("nfs_root" in r.message and "Stopping" in r.message for r in caplog.records)
    assert service.fake[2].log == []


# -- whether a caller can tell an unknown state from a hold ------------------
# For a reader other than the watchdog (the site's deploy-hold page): unreadable
# marks only the reads that leave "is the root being updated?" unanswered. The
# watchdog itself does not look at it: its holds and alarms are those above.


@pytest.mark.parametrize("name", ["update.lock", "generation"])
def test_a_file_that_cannot_be_read_leaves_the_state_unknown(root, tmp_path, name):
    (tmp_path / "root/etc/nfsroot-watchdog" / name).mkdir(parents=True)
    got = read_root(root(), WALL, 3600)
    assert got.unreadable is True
    assert got.hold.startswith("cannot tell ") and got.alarm is True and got.generation is None


def test_an_inhibit_that_cannot_be_checked_leaves_the_state_unknown(root, monkeypatch):
    path = root(generation=line(DAY))
    real = os.path.lexists

    def lexists(p):
        if p.endswith("inhibit"):
            raise PermissionError(13, "Permission denied", p)
        return real(p)

    monkeypatch.setattr("fleet_watchdog.root.os.path.lexists", lexists)
    got = read_root(path, WALL, 3600)
    assert got.unreadable is True
    assert got.hold.startswith("cannot tell when") and got.alarm is True and got.generation is None


@pytest.mark.parametrize("text", ["", "soon\n", "-5 x\n"])
def test_a_marker_that_says_no_time_leaves_the_state_unknown(root, text):
    got = read_root(root(generation=text), WALL, 3600)
    assert got.unreadable is True
    assert got.hold and got.alarm is True and got.generation is None


@pytest.mark.parametrize("text", ["", "soon\n", "-5 x\n"])
def test_a_lock_that_says_no_time_is_known_to_hold(root, text):
    got = read_root(root(update_lock=text), WALL, 3600)
    assert got.unreadable is False
    assert got.hold and got.alarm is True


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"inhibit": ""},
        {"update_lock": line(60)},
        {"update_lock": line(DAY + 60)},
        {"generation": line(60)},
        {"generation": line(3600)},
        {"generation": line(-DAY)},
    ],
    ids=["never updated", "inhibited", "lock", "stuck lock", "in the window", "after the window", "from the future"],
)
def test_every_state_that_can_be_told_is_not_unreadable(root, files):
    assert read_root(root(**files), WALL, 3600).unreadable is False
