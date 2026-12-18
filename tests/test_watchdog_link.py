"""The narrow mode (cfg.mode "link", the default): a port is cut only when it draws power, has no link and answers no
ping, two sweeps in a row, and nobody switched it off. Built from welland's switch 2 as read on 18 Dec 2026 at 10:39:

- ports 11 and 13: Pi 3B+ hung in their boot firmware after a restart; link down, PoE delivering 1.9 W;
- port 37: link down, PoE searching (nothing drawing power);
- port 2: a working board, link up, delivering (a visitor may be on it);
- port 12: PoE switched off by a person (as switch 1 ports 12 and 16 are);
- port 25: delivering, but a person switched its link off.
"""

import logging
from types import SimpleNamespace

import pytest
from netgear_switch import PoEDetect
from netgear_switch.snmp_write import PoeCycleTimeouts

from fleet_watchdog import ping as ping_mod
from fleet_watchdog.config import WatchdogConfig, load_config
from fleet_watchdog.policy import BoardState, Reason, decide_link
from fleet_watchdog.root import Root
from fleet_watchdog.service import Watchdog
from fleet_watchdog.switches import PortSnapshot, make_board

HUNG, HUNG2, EMPTY, WORKING, PERSON_OFF, LINK_OFF = (make_board(2, p, "10.21") for p in (11, 13, 37, 2, 12, 25))
# As read at 13:00 the same day: port 14 drawing 1.9 W with no link for days, and seven Orange Pi PC boards on ports
# 18 to 24 waiting in USB FEL mode (0.6 to 1.3 W, no link) for days. No link of theirs was seen up.
LONG_DEAD = make_board(2, 14, "10.21")
IN_FEL = [make_board(2, p, "10.21") for p in range(18, 25)]


class Switch:
    """Switch 2 in memory: PoE as read, links as read, and every write."""

    def __init__(self):
        self.detect = {
            HUNG.port: PoEDetect.DELIVERING, HUNG2.port: PoEDetect.DELIVERING, EMPTY.port: PoEDetect.SEARCHING,
            WORKING.port: PoEDetect.DELIVERING, PERSON_OFF.port: PoEDetect.DELIVERING,
            LINK_OFF.port: PoEDetect.DELIVERING, LONG_DEAD.port: PoEDetect.DELIVERING,
            **{board.port: PoEDetect.DELIVERING for board in IN_FEL},
        }
        self.watts = {HUNG.port: 1900, HUNG2.port: 1900, WORKING.port: 4500, LINK_OFF.port: 3000, LONG_DEAD.port: 1900,
                      **{board.port: 1200 for board in IN_FEL}}
        self.link_up = {WORKING.port}
        self.off = {PERSON_OFF.port}
        self.link_off = {LINK_OFF.port}
        self.oper = {}  # ifOperStatus other than up (1) or down (2), by port; None: no row
        self.log = []

    def set_poe(self, port, on):
        self.log.append((port, on))
        (self.off.discard if on else self.off.add)(port)

    def get_poe(self):
        return [
            SimpleNamespace(
                port=port, admin_enabled=port not in self.off,
                detect=PoEDetect.DISABLED if port in self.off else detect,
                power_mw=None if port in self.off else self.watts.get(port),
            )
            for port, detect in self.detect.items()
        ]

    def get_ports(self):
        return [
            SimpleNamespace(
                port=port, admin_enabled=port not in self.link_off,
                link_up=port in self.link_up,  # as the library: oper_status == 1
                oper_status=self.oper.get(port, 1 if port in self.link_up else 2),
            )
            for port in self.detect
        ]

    def writes(self, board):
        return [on for port, on in self.log if port == board.port]


SPEC = SimpleNamespace(
    index=2, model="s3300", mgmt_host="192.0.2.2", access_ports=48, gateway_trunk_port=51,
    downstream_trunk_ports=(), house_uplink_port=52,
)


class Service(Watchdog):
    def __init__(self, cfg, sw, **kwargs):
        self.sw = sw
        super().__init__(cfg, **kwargs)

    def specs(self):
        return [SPEC]

    def switch(self, index):
        assert index == 2
        return self.sw


class Ping:
    """Nothing answers at any address unless told; every address asked is kept."""

    def __init__(self, answering=(), broken=False):
        self.answering = set(answering)
        self.broken = broken
        self.asked = []
        self.during = None  # called at each ping: what happens in the world meanwhile

    def __call__(self, ip):
        self.asked.append(ip)
        if self.during:
            self.during(ip)
        if self.broken:
            raise ping_mod.PingError("ping: socket: Operation not permitted")
        return ip in self.answering


def no_login(board):
    raise AssertionError(f"the narrow mode logged in to {board}")


@pytest.fixture()
def make(tmp_path):
    (tmp_path / "root/etc").mkdir(parents=True)
    now = [100000.0]

    def build(sw=None, ping=None, **settings):
        cfg = WatchdogConfig(
            switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh",
            state_dir=str(tmp_path), nfs_root=str(tmp_path / "root"), **settings,
        )
        wd = Service(
            cfg, sw or Switch(), probe=no_login, ping=ping or Ping(), sleep=lambda s: None,
            clock=lambda: now[0], wall=lambda: now[0], poe_timeouts=PoeCycleTimeouts(0.0, 0.0, 0.0),
        )
        wd.now = now
        # The two hung Pis were up ten minutes before (they hung at a restart). Nothing else was seen up yet.
        for board in (HUNG, HUNG2):
            wd.states.setdefault(board, BoardState()).link_up_at = int(now[0]) - 600
        return wd

    return build


def sweeps(wd, n=1, step=300.0):
    for _ in range(n):
        decision = wd.sweep()
        wd.now[0] += step
    return decision


def test_it_is_the_default():
    assert WatchdogConfig(switches_config="", pib_network="", ssh_key="", known_hosts="", state_dir="",
                          nfs_root="").mode == "link"


def test_the_configuration_file_gives_it_unless_it_names_ssh(tmp_path):
    base = "switches_config: /s\npib_network: '10.21'\nssh_key: /k\nknown_hosts: /kh\nstate_dir: /sd\nnfs_root: /n\n"
    (tmp_path / "a.yml").write_text(base)
    (tmp_path / "b.yml").write_text(base + "mode: ssh\n")
    (tmp_path / "c.yml").write_text(base + "mode: everything\n")
    assert load_config(str(tmp_path / "a.yml")).mode == "link"
    assert load_config(str(tmp_path / "b.yml")).mode == "ssh"
    with pytest.raises(ValueError, match="'mode' must be one of link, ssh"):
        load_config(str(tmp_path / "c.yml"))


def test_the_two_hung_pis_are_cut_at_the_second_sweep_and_nothing_else_is_touched(make):
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    first = sweeps(wd)
    assert first.cycles == () and sw.log == []
    second = sweeps(wd)
    assert {board for board, _ in second.cycles} == {HUNG, HUNG2}
    assert all(reason is Reason.NO_LINK for _, reason in second.cycles)
    assert sw.writes(HUNG) == [False, True] and sw.writes(HUNG2) == [False, True]
    for board in (EMPTY, WORKING, PERSON_OFF, LINK_OFF, LONG_DEAD, *IN_FEL):
        assert sw.writes(board) == []
    # Only the two ports with power and no link are pinged: never a board whose link is up.
    assert set(ping.asked) == {HUNG.ip, HUNG2.ip}


def test_a_port_with_no_link_and_nothing_drawing_power_is_never_cut(make):
    sw = Switch()
    wd = make(sw)
    sweeps(wd, 20)
    assert sw.writes(EMPTY) == []


def test_a_board_whose_link_is_up_is_never_cut_whatever_it_does(make):
    """A visitor reaches a board only over its link. While it is up the board is not looked at at all: no login, no
    ping, no camera; a stopped sshd or a loaded Pi changes nothing here."""
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    sweeps(wd, 20)
    assert sw.writes(WORKING) == [] and WORKING.ip not in ping.asked


def test_a_port_a_person_switched_off_stays_off(make):
    sw = Switch()
    wd = make(sw)
    sweeps(wd, 20)
    assert sw.writes(PERSON_OFF) == [] and PERSON_OFF.port in sw.off
    assert sw.writes(LINK_OFF) == []


def test_something_that_answers_a_ping_is_not_cut(make):
    sw = Switch()
    wd = make(sw, Ping(answering={HUNG.ip}))
    sweeps(wd, 5)
    assert sw.writes(HUNG) == [] and sw.writes(HUNG2) != []


def test_a_ping_that_cannot_be_sent_judges_nothing(make, caplog):
    sw = Switch()
    wd = make(sw, Ping(broken=True))
    with caplog.at_level(logging.WARNING, logger="fleet_watchdog"):
        sweeps(wd, 5)
    assert sw.log == []
    assert any("the ping could not be sent" in r.message for r in caplog.records)


def test_a_person_who_switches_the_port_off_during_the_last_look_is_obeyed(make):
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    sweeps(wd)
    # The last look pings first; meanwhile somebody switches port 11 off at the board page.
    ping.during = lambda ip: sw.set_poe(HUNG.port, False) if ip == HUNG.ip and wd.states[HUNG].consecutive_failures >= 2 else None
    sweeps(wd)
    assert sw.writes(HUNG) == [False]  # the person's "off", and nothing after it
    assert HUNG.port in sw.off


def test_a_board_whose_link_came_up_by_the_last_look_is_left_alone(make):
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    sweeps(wd)
    ping.during = lambda ip: sw.link_up.add(HUNG.port) if wd.states[HUNG].consecutive_failures >= 2 else None
    sweeps(wd)
    assert sw.writes(HUNG) == []


def test_never_a_second_cut_inside_the_boot_grace(make):
    sw = Switch()
    wd = make(sw, boot_grace=900.0)
    sweeps(wd, 3)  # 0, 300, 600 s after the start: inside the grace from the start, so nothing
    assert sw.writes(HUNG) == []
    sweeps(wd)  # 900 s
    assert sw.writes(HUNG) == [False, True]
    sweeps(wd, 3)  # 900 s at 300 s a sweep: still inside the grace of that cut
    assert sw.writes(HUNG) == [False, True]
    sweeps(wd, 2)  # then two sweeps in a row again
    assert sw.writes(HUNG) == [False, True, False, True]


def test_a_restart_just_after_a_cut_does_not_cut_again_inside_the_grace(make):
    """The time of a cut is not in the memory, so a new start waits boot_grace before it cuts anything."""
    sw = Switch()
    wd = make(sw, boot_grace=900.0)
    wd.first_sweep = False
    wd.started_at -= 900.0
    sweeps(wd, 2)
    assert sw.writes(HUNG) == [False, True]
    again = make(sw, boot_grace=900.0)  # restarted 60 s after the cut
    again.now[0] += 60
    sweeps(again, 3)
    assert sw.writes(HUNG) == [False, True]
    sweeps(again, 2)
    assert sw.writes(HUNG)[2:] == [False, True]


@pytest.mark.parametrize("oper", [3, 4, 5, 6, 7, None])
def test_a_link_the_switch_reports_neither_up_nor_down_is_never_cut(make, oper, caplog):
    """Testing, unknown, dormant, notPresent, lowerLayerDown, or no row: not a reading of "down"."""
    sw = Switch()
    sw.oper[HUNG.port] = oper
    wd = make(sw)
    with caplog.at_level(logging.WARNING, logger="fleet_watchdog"):
        sweeps(wd, 5)
    assert sw.writes(HUNG) == [] and sw.writes(HUNG2)[:2] == [False, True]
    assert any("neither up nor down" in r.message for r in caplog.records)


def test_the_last_look_wants_the_link_reported_down_not_just_not_up(make):
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    sweeps(wd)
    ping.during = lambda ip: sw.oper.__setitem__(HUNG.port, 4) if wd.states[HUNG].consecutive_failures >= 2 else None
    sweeps(wd)
    assert sw.writes(HUNG) == []


def test_a_link_that_comes_up_for_a_moment_while_booting_does_not_give_the_cap_back(make):
    sw = Switch()
    wd = make(sw, boot_grace=600.0)
    wd.first_sweep = False
    wd.started_at -= 600.0
    sweeps(wd, 2)
    assert sw.writes(HUNG) == [False, True] and wd.states[HUNG].unanswered_cycles == 1
    sw.link_up.add(HUNG.port)  # up for one sweep inside the grace, then down again
    sweeps(wd)
    sw.link_up.discard(HUNG.port)
    assert wd.states[HUNG].unanswered_cycles == 1


def test_the_cap_then_it_is_given_up_until_its_link_comes_up(make, caplog):
    sw = Switch()
    wd = make(sw, max_recovery_attempts=5, boot_grace=0.0)
    with caplog.at_level(logging.ERROR, logger="fleet_watchdog"):
        sweeps(wd, 30)
    assert sw.writes(HUNG) == [False, True] * 5
    assert any("given up until its link comes up" in r.message for r in caplog.records)
    sw.link_up.add(HUNG.port)
    sweeps(wd, 2)  # up at two sweeps in a row: it came up
    assert wd.states[HUNG].unanswered_cycles == 0
    sw.link_up.discard(HUNG.port)
    sweeps(wd, 2)
    assert sw.writes(HUNG) == [False, True] * 6


def test_the_first_sweep_after_a_start_cuts_nothing(make):
    sw = Switch()
    wd = make(sw)
    wd.states[HUNG] = BoardState(consecutive_failures=9, link_up_at=int(wd.now[0]) - 600)
    sweeps(wd)
    assert sw.log == []


def test_a_dry_run_cuts_nothing_and_writes_no_memory(make, tmp_path):
    sw = Switch()
    wd = make(sw)
    wd.first_sweep = False
    wd.sweep(dry_run=True)
    wd.now[0] += 300
    decision = wd.sweep(dry_run=True)
    assert {b for b, _ in decision.cycles} == {HUNG, HUNG2}
    assert sw.log == [] and not (tmp_path / "ports.json").exists()


# -- the rule alone -----------------------------------------------------------

def snap(board, detect=PoEDetect.DELIVERING, link_up=False, admin=True, link_enabled=True):
    return PortSnapshot(board=board, detect=detect, admin_enabled=admin, link_enabled=link_enabled, power_mw=1900,
                        link_up=link_up)


CFG = WatchdogConfig(switches_config="/s", pib_network="10.21", ssh_key="/k", known_hosts="/kh", state_dir="/sd",
                     nfs_root="/n")
ALIVE = [snap(make_board(2, p, "10.21"), link_up=True) for p in range(1, 9)]


def test_nothing_while_the_root_is_updated_and_the_count_starts_again():
    states = {}
    for _ in range(3):
        d = decide_link([snap(HUNG), *ALIVE], {HUNG: False}, states, CFG, 0.0, False, Root(hold="the root is updated"), wall=0.0)
        assert d.cycles == () and d.hold
    assert states[HUNG].consecutive_failures == 0


def test_most_powered_ports_without_a_link_at_once_is_the_switch():
    dead = [snap(make_board(2, p, "10.21")) for p in range(20, 26)]
    states = {s.board: BoardState(consecutive_failures=5, link_up_at=0) for s in dead}
    d = decide_link([*dead, *ALIVE[:2]], {s.board: False for s in dead}, states, CFG, 0.0, False, Root(), wall=0.0)
    assert d.breaker_tripped and d.cycles == ()


def test_most_powered_ports_of_one_switch_without_a_link_is_that_switch():
    dead = [snap(make_board(3, p, "10.21")) for p in range(1, 5)]
    elsewhere = [snap(make_board(2, p, "10.21"), link_up=True) for p in range(1, 21)]
    states = {s.board: BoardState(consecutive_failures=5, link_up_at=0) for s in dead}
    d = decide_link([*dead, *elsewhere], {s.board: False for s in dead}, states, CFG, 0.0, False, Root(), wall=0.0)
    assert d.breaker_tripped and d.cycles == ()


def test_at_most_max_cycles_per_sweep():
    dead = [snap(make_board(2, p, "10.21")) for p in range(20, 26)]
    many = [snap(make_board(2, p, "10.21"), link_up=True) for p in range(1, 19)]
    states = {s.board: BoardState(consecutive_failures=5, link_up_at=0) for s in dead}
    d = decide_link([*dead, *many], {s.board: False for s in dead}, states, CFG, 0.0, False, Root(), wall=0.0)
    assert len(d.cycles) == CFG.max_cycles_per_sweep and len(d.waiting) == 6 - CFG.max_cycles_per_sweep


def test_no_switch_answers_is_unhealthy():
    assert decide_link([], {}, {}, CFG, 0.0, False, Root(), wall=0.0).unhealthy


# -- the ping -----------------------------------------------------------------

def run_exiting(code, stderr=""):
    return lambda argv, **kw: SimpleNamespace(returncode=code, stdout="", stderr=stderr)


def test_the_ping_reads_iputils_exit_codes():
    assert ping_mod.answers("10.21.2.11", run=run_exiting(0)) is True
    assert ping_mod.answers("10.21.2.11", run=run_exiting(1)) is False
    with pytest.raises(ping_mod.PingError, match="exit 2"):
        ping_mod.answers("10.21.2.11", run=run_exiting(2, "ping: connect: Network is unreachable"))


def test_a_ping_program_that_cannot_run_is_an_error_not_an_absent_board():
    def missing(argv, **kw):
        raise FileNotFoundError("ping")
    with pytest.raises(ping_mod.PingError):
        ping_mod.answers("10.21.2.11", run=missing)


def test_each_condition_alone_keeps_a_port_from_being_counted():
    """Each condition by itself, so that none of them stands only because another one happens to cover it."""
    cases = {
        "a person switched its power off (the switch still says delivering)": snap(HUNG, admin=False),
        "a person switched its link off": snap(HUNG, link_enabled=False),
        "its link is up": snap(HUNG, link_up=True),
        "nothing draws power": snap(HUNG, detect=PoEDetect.SEARCHING),
        "the link was not read": snap(HUNG, link_up=None),
    }
    for why, port in cases.items():
        states = {HUNG: BoardState(consecutive_failures=5, link_up_at=0)}
        d = decide_link([port, *ALIVE], {HUNG: False}, states, CFG, 0.0, False, Root(), wall=0.0)
        assert d.cycles == () and states[HUNG].consecutive_failures == 0, why
    states = {HUNG: BoardState(consecutive_failures=5, link_up_at=0)}
    d = decide_link([snap(HUNG), *ALIVE], {HUNG: True}, states, CFG, 0.0, False, Root(), wall=0.0)
    assert d.cycles == () and states[HUNG].consecutive_failures == 0, "something answers a ping"


class LateSwitch(Switch):
    """A switch that reads a port off at once, but still says it delivers: the two are separate readings."""

    def get_poe(self):
        rows = super().get_poe()
        for row in rows:
            if not row.admin_enabled and row.port != PERSON_OFF.port:
                row.detect = PoEDetect.DELIVERING
        return rows


def test_the_last_look_obeys_a_persons_off_even_while_the_switch_still_says_delivering(make):
    sw, ping = LateSwitch(), Ping()
    wd = make(sw, ping)
    sweeps(wd)
    ping.during = lambda ip: sw.set_poe(HUNG.port, False) if ip == HUNG.ip and wd.states[HUNG].consecutive_failures >= 2 else None
    sweeps(wd)
    assert sw.writes(HUNG) == [False]


def test_the_last_look_leaves_a_port_that_answers_a_ping_by_now(make):
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    sweeps(wd)
    ping.during = lambda ip: ping.answering.add(HUNG.ip) if ip == HUNG.ip and wd.states[HUNG].consecutive_failures >= 2 else None
    sweeps(wd)
    assert sw.writes(HUNG) == []



# -- only a board that was up and did not come back ------------------------------

def test_ports_whose_link_was_never_seen_up_are_never_cut_nor_pinged(make, caplog):
    """Port 14 and the seven Orange Pis in FEL: power, no link, for days. A person's job, not this service's."""
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    with caplog.at_level(logging.INFO, logger="fleet_watchdog"):
        sweeps(wd, 30)
    for board in (LONG_DEAD, *IN_FEL):
        assert sw.writes(board) == [] and board.ip not in ping.asked
    assert any("pi-sw2-p14" in r.message and "last seen up never" in r.message for r in caplog.records)


def test_a_first_start_with_no_memory_cuts_nothing_until_it_has_seen_a_link_up(make):
    sw, ping = Switch(), Ping()
    wd = make(sw, ping)
    for board in (HUNG, HUNG2):
        wd.states[board].link_up_at = None
    sweeps(wd, 20)
    assert sw.log == [] and ping.asked == []


def test_a_board_seen_up_by_this_service_that_then_hangs_is_cut(make):
    sw, ping = Switch(), Ping()
    sw.link_up.add(LONG_DEAD.port)
    wd = make(sw, ping)
    sweeps(wd)  # up: seen
    sw.link_up.discard(LONG_DEAD.port)  # a restart; it hangs in its boot firmware
    sweeps(wd, 3)
    assert sw.writes(LONG_DEAD)[:2] == [False, True]


@pytest.mark.parametrize(("hours_ago", "cut"), [(23.9, True), (24.1, False)])
def test_the_window_is_link_seen_window(make, hours_ago, cut):
    sw = Switch()
    wd = make(sw)
    wd.states[HUNG].link_up_at = int(wd.now[0] - hours_ago * 3600)
    sweeps(wd, 2)
    assert (sw.writes(HUNG) == [False, True]) is cut


def test_a_port_left_off_once_the_window_has_passed(make):
    """A board cut, given up, and dead longer than the window is no longer looked at: a person's job."""
    sw = Switch()
    wd = make(sw, max_recovery_attempts=2, boot_grace=0.0, link_seen_window=3600.0)
    sweeps(wd, 40, step=300.0)
    assert sw.writes(HUNG) == [False, True] * 2


def test_the_time_a_link_was_seen_up_survives_a_restart(make):
    sw = Switch()
    sw.link_up.add(LONG_DEAD.port)
    wd = make(sw)
    sweeps(wd)
    sw.link_up.discard(LONG_DEAD.port)
    again = make(sw)  # a new process, reading ports.json
    again.now[0] += 60
    assert again.states[LONG_DEAD].link_up_at is not None
    sweeps(again, 3)
    assert sw.writes(LONG_DEAD)[:2] == [False, True]


def test_a_link_up_at_one_sweep_only_does_not_give_the_cap_back(make):
    """A flapping link (acorn-hawthorn's host has a bad one): seen up at single sweeps, down between."""
    sw = Switch()
    wd = make(sw, max_recovery_attempts=2, boot_grace=0.0)
    for _ in range(10):
        sweeps(wd, 3)
        sw.link_up.add(HUNG.port)
        sweeps(wd)
        sw.link_up.discard(HUNG.port)
    assert sw.writes(HUNG) == [False, True] * 2


def test_a_link_time_ahead_of_the_clock_is_not_seen_up_lately(make):
    """A clock set back after the time was written: the port would stay a candidate until the clock caught up."""
    sw = Switch()
    wd = make(sw)
    wd.states[HUNG].link_up_at = int(wd.now[0] + 5 * 86400)
    sweeps(wd, 5)
    assert sw.writes(HUNG) == [] and sw.writes(HUNG2)[:2] == [False, True]


def test_an_unreadable_sweep_between_two_sweeps_up_does_not_give_the_cap_back():
    board = make_board(2, 11, "10.21")
    states = {board: BoardState(unanswered_cycles=2, link_up_at=0)}
    for port in (snap(board, link_up=True), snap(board, detect=PoEDetect.UNKNOWN), snap(board, link_up=True)):
        decide_link([port, *ALIVE], {}, states, CFG, 10000.0, False, Root(), wall=0.0)
    assert states[board].unanswered_cycles == 2
