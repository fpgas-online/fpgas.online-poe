"""snmp_switch.poller: link changes, bounces, and which leases it releases, from scripted SNMP answers."""

import logging

import pytest
from netgear_switch.protocols.snmp.client import SnmpError, SnmpRow

from snmp_switch.poller import (
    IF_LAST_CHANGE,
    IF_OPER_STATUS,
    OUTAGE_LOG_SECONDS,
    SYS_UPTIME,
    Lease,
    Poller,
    PollError,
    board_ports,
    duration,
    parse_read,
    request_oids,
)
from snmp_switch.release import Release, Released
from switch_setup.plan import SwitchSpec

# a small switch: ports 1-6 are access ports, 6 is also the gateway trunk (so not a board port), 8 the uplink
SPEC = SwitchSpec(index=2, model="s3300", mgmt_host="192.0.2.1", access_ports=6,
                  gateway_trunk_port=6, downstream_trunk_ports=(), house_uplink_port=8)
OTHER = SwitchSpec(index=1, model="gsm7252ps", mgmt_host="192.0.2.2", access_ports=3,
                   gateway_trunk_port=7, downstream_trunk_ports=(), house_uplink_port=8)
LEASE_SECONDS = 300


def rows(spec, uptime, oper, last_change=None, drop=(), extra=()):
    """The rows one GET of request_oids(spec) would give. oper/last_change: {port: value}, default up / 0."""
    last_change = last_change or {}
    out = [SnmpRow(SYS_UPTIME, uptime, "Timeticks")]
    for p in board_ports(spec):
        out.append(SnmpRow(f"{IF_OPER_STATUS}.{p}", oper.get(p, 1), "INTEGER"))
        out.append(SnmpRow(f"{IF_LAST_CHANGE}.{p}", last_change.get(p, 0), "Timeticks"))
    out = [r for r in out if r.oid not in {f"{IF_OPER_STATUS}.{p}" for p in drop}]
    return out + list(extra)


class Script:
    """The poller's surroundings, scripted per poll."""

    def __init__(self, specs=(SPEC,)):
        self.answers = {s.index: [] for s in specs}
        self.leases = []
        self.addresses = {(s.index, p): {f"10.21.{s.index}.{p}", f"2404:e80:a137:21{s.index:02d}::{p}"}
                          for s in specs for p in board_ports(s)}
        self.released = []
        self.release_outcome = Released.RELEASED
        self.published = []
        self.kept_alive = 0
        self.tables_read = 0
        self.now = 1_000_000.0
        self.mono = 5_000.0  # the monotonic clock, for the outage lengths: it only runs forward
        self.poller = Poller(
            specs=list(specs), read=self.read, port_table=self.port_table,
            leases=lambda: list(self.leases), release=self.release, publish=self.published.append,
            keepalive=self.keepalive, clock=lambda: self.now, monotonic=lambda: self.mono)

    def port_table(self):
        self.tables_read += 1
        return self.addresses, LEASE_SECONDS

    def keepalive(self):
        self.kept_alive += 1

    def read(self, spec):
        answer = self.answers[spec.index].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def release(self, spec, port, cause):
        # the watchdog was fed before this release
        assert self.kept_alive == len(self.released) + 1
        self.released.append((spec.index, port, cause))
        return Release(self.release_outcome, "the script's words")

    def poll(self, *answers, seconds=2):
        for spec, answer in zip(self.poller.specs, answers, strict=True):
            self.answers[spec.index].append(answer)
        self.now += seconds
        self.mono += seconds
        return [(c.switch, c.port, c.link) for c in self.poller.poll_once()]


def test_board_ports_leave_out_trunks_and_uplinks():
    assert board_ports(SPEC) == [1, 2, 3, 4, 5]


def test_one_get_asks_for_uptime_and_both_columns_of_every_board_port():
    oids = request_oids(SPEC)
    assert oids[0] == SYS_UPTIME and len(oids) == 1 + 2 * 5
    assert f"{IF_OPER_STATUS}.5" in oids and f"{IF_LAST_CHANGE}.5" in oids and f"{IF_OPER_STATUS}.6" not in oids


@pytest.mark.parametrize("bad", [
    lambda: rows(SPEC, 100, {}, drop=(3,)),  # a port missing
    lambda: rows(SPEC, 100, {}, extra=[SnmpRow(f"{IF_OPER_STATUS}.9", 1, "INTEGER")]),  # one not asked for
    lambda: rows(SPEC, 100, {}) + rows(SPEC, 100, {})[1:2],  # one twice
    lambda: [SnmpRow(r.oid, "up", "STRING") if r.oid.endswith(".8.2") else r for r in rows(SPEC, 100, {})],
])
def test_anything_but_a_complete_reading_is_refused(bad):
    with pytest.raises(PollError):
        parse_read(SPEC, bad())


def test_the_first_reading_reports_nothing():
    s = Script()
    assert s.poll(rows(SPEC, 100, {3: 2})) == []
    assert s.published == [] and s.released == []


def test_a_link_going_down_is_reported_and_its_lease_released_at_once():
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    assert s.poll(rows(SPEC, 300, {3: 2}, {3: 250})) == [(2, 3, "down")]
    assert s.released == [(2, 3, "link-down")]
    assert s.published == [{"schema": 1, "switch": 2, "port": 3, "hostname": "pi-sw2-p3", "link": "down",
                            "at": s.published[0]["at"]}]
    assert s.published[0]["at"].endswith("+00:00")


def test_a_link_coming_up_is_reported_and_nothing_is_released():
    s = Script()
    s.poll(rows(SPEC, 100, {3: 2}))
    assert s.poll(rows(SPEC, 300, {}, {3: 250})) == [(2, 3, "up")]
    assert s.released == []


def test_a_flap_between_two_polls_is_a_bounce_and_releases_the_lease_from_before_it():
    s = Script()
    s.poll(rows(SPEC, 100, {}, {3: 50}))
    before = s.now
    s.leases = [Lease("10.21.2.3", int(before) - 60 + LEASE_SECONDS)]  # granted a minute before the last reading
    assert s.poll(rows(SPEC, 300, {}, {3: 260})) == [(2, 3, "bounced")]
    assert s.released == [(2, 3, "link-down")]


def test_a_bounce_keeps_the_lease_the_board_took_after_it():
    s = Script()
    s.poll(rows(SPEC, 100, {}, {3: 50}))
    s.leases = [Lease("10.21.2.3", int(s.now) + 1 + LEASE_SECONDS)]  # granted after the last reading: the new boot's
    assert s.poll(rows(SPEC, 300, {}, {3: 260})) == [(2, 3, "bounced")]
    assert s.released == []


def test_up_then_no_reading_then_up_with_a_new_last_change_is_a_bounce():
    s = Script()
    s.poll(rows(SPEC, 100, {}, {3: 50}))
    assert s.poll(rows(SPEC, 300, {3: 5}, {3: 260})) == []
    assert s.poll(rows(SPEC, 500, {}, {3: 400})) == [(2, 3, "bounced")]


def test_ports_that_stay_up_cause_nothing():
    s = Script()
    s.poll(rows(SPEC, 100, {}, {1: 5}))
    assert s.poll(rows(SPEC, 300, {}, {1: 5})) == []
    assert s.released == [] and s.published == []


@pytest.mark.parametrize("value", [3, 5, 6, 7])
def test_an_oper_status_that_is_neither_up_nor_down_is_no_reading(value):
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    assert s.poll(rows(SPEC, 300, {3: value}, {3: 250})) == []
    assert s.released == []


@pytest.mark.parametrize("failure", [TimeoutError("no answer"), "partial"])
def test_a_switch_that_does_not_answer_whole_changes_nothing(failure):
    s = Script()
    s.leases = [Lease("10.21.2.3", 1_000_400)]
    s.poll(rows(SPEC, 100, {}))
    broken = rows(SPEC, 300, {3: 2}, drop=(1,)) if failure == "partial" else failure
    for _ in range(3):
        assert s.poll(broken) == []
    assert s.released == [] and s.published == []
    # and when it answers again, its state is compared with the last complete reading
    assert s.poll(rows(SPEC, 400, {3: 2}, {3: 350})) == [(2, 3, "down")]


def test_a_switch_reboot_is_a_new_baseline():
    s = Script()
    s.poll(rows(SPEC, 100_000, {}))
    assert s.poll(rows(SPEC, 500, {3: 2}, {3: 400})) == []
    assert s.released == []


def test_a_down_port_holding_an_old_lease_is_released_on_the_second_down_reading():
    s = Script()
    s.poll(rows(SPEC, 100, {3: 2}))  # down from the start: the first reading is a baseline
    # granted (expiry - 300 s) well before the port was first read down
    s.leases = [Lease("10.21.2.3", int(s.now) - 1000 + LEASE_SECONDS)]
    s.poll(rows(SPEC, 300, {3: 2}))
    assert s.released == [(2, 3, "down-port")]


def test_the_v6_lease_of_a_down_port_counts_too():
    s = Script()
    s.leases = [Lease("2404:e80:a137:2102::3", 0)]  # a lease that never expires
    s.poll(rows(SPEC, 100, {3: 2}))
    s.poll(rows(SPEC, 300, {3: 2}))
    assert s.released == [(2, 3, "down-port")]


def test_one_down_reading_is_not_enough_to_release():
    s = Script()
    s.leases = [Lease("10.21.2.3", 0)]
    s.poll(rows(SPEC, 100, {3: 2}))
    assert s.released == []


def test_a_lease_granted_after_the_port_was_first_read_down_is_left_alone():
    s = Script()
    s.poll(rows(SPEC, 100, {3: 2}))
    first_down = s.now
    s.leases = [Lease("10.21.2.3", int(first_down) + 1 + LEASE_SECONDS)]  # granted a second after that reading
    s.poll(rows(SPEC, 300, {3: 2}))
    s.poll(rows(SPEC, 500, {3: 2}))
    assert s.released == []


def test_an_up_port_with_a_lease_is_left_alone():
    s = Script()
    s.leases = [Lease("10.21.2.3", 0)]
    for uptime in (100, 300, 500):
        s.poll(rows(SPEC, uptime, {}))
    assert s.released == []


def test_a_lease_of_another_port_is_not_this_ports():
    s = Script()
    s.leases = [Lease("10.21.2.4", 0)]  # port 4, which is up
    s.poll(rows(SPEC, 100, {3: 2}))
    s.poll(rows(SPEC, 300, {3: 2}))
    assert s.released == []


def test_an_unreadable_lease_table_skips_the_reconciliation_and_says_so_once(caplog):
    s = Script()

    def broken():
        raise ValueError("half written")

    s.poller.leases = broken
    for uptime in (100, 300, 500, 700):
        s.poll(rows(SPEC, uptime, {3: 2}))
    assert s.released == []
    assert sum("reconciliation skipped" in r.message for r in caplog.records) == 1


def test_a_failing_release_backs_off():
    s = Script()
    s.release_outcome = Released.FAILED
    s.leases = [Lease("10.21.2.3", 0)]
    uptime = 100
    for _ in range(12):
        s.poll(rows(SPEC, uptime, {3: 2}))
        uptime += 200
    tries = len(s.released)
    # polls 2, 3, 5, 9 (1, 2, 4 polls apart), not every one of the 11 down readings after the first
    assert tries == 4


def test_a_release_that_works_again_resets_the_backoff():
    s = Script()
    s.release_outcome = Released.FAILED
    s.leases = [Lease("10.21.2.3", 0)]
    s.poll(rows(SPEC, 100, {3: 2}))
    s.poll(rows(SPEC, 300, {3: 2}))  # tried, fails: the next try is one poll on
    s.poll(rows(SPEC, 500, {3: 2}))  # tried, fails twice in a row: the next try is two polls on
    s.release_outcome = Released.RELEASED
    s.poll(rows(SPEC, 700, {3: 2}))  # skipped
    s.poll(rows(SPEC, 900, {3: 2}))  # tried, works
    s.poll(rows(SPEC, 1100, {3: 2}))  # the scripted lease is still there: tried again at once, no backoff left
    assert len(s.released) == 4
    # two of them worked, with their records published: none counted as unpublished
    assert (s.poller.totals["releases"], s.poller.totals["unpublished"], s.poller.totals["failed"]) == (2, 0, 2)


def test_a_release_whose_record_was_not_published_is_a_release_not_a_failure(caplog):
    """The leases are gone; only the record is missing (release logs that as a warning). No failure counted, no
    backoff: the next down reading of a port still holding a lease tries again at once."""
    s = Script()
    s.release_outcome = Released.RELEASED_UNPUBLISHED
    s.leases = [Lease("10.21.2.3", 0)]
    uptime = 100
    with caplog.at_level(logging.WARNING, "snmp_switch.poller"):
        for _ in range(6):
            s.poll(rows(SPEC, uptime, {3: 2}))
            uptime += 200
    assert len(s.released) == 5  # every poll after the first down reading: no backoff
    assert s.poller.totals["failed"] == 0 and s.poller.totals["releases"] == 5 and s.poller.totals["unpublished"] == 5
    assert "failed" not in caplog.text


def test_two_switches_are_kept_apart():
    s = Script(specs=(SPEC, OTHER))
    s.poll(rows(SPEC, 100, {}), rows(OTHER, 100, {}))
    assert s.poll(rows(SPEC, 300, {}), rows(OTHER, 300, {3: 2}, {3: 250})) == [(1, 3, "down")]
    assert s.released == [(1, 3, "link-down")]
    assert s.published[0]["hostname"] == "pi-sw1-p3"


def test_a_lease_from_before_the_lease_time_was_shortened_is_released():
    s = Script()
    s.poll(rows(SPEC, 100, {3: 2}))
    # a 12 h lease granted 2 h ago: 10 h left, longer than the 5 min lease time any lease granted now gets
    s.leases = [Lease("10.21.2.3", int(s.now) + 10 * 3600)]
    s.poll(rows(SPEC, 300, {3: 2}))
    assert s.released == [(2, 3, "down-port")]


def test_ports_conf_is_read_again_for_each_check():
    s = Script()
    s.leases = [Lease("10.21.2.3", 0)]
    for uptime in (100, 300, 500):
        s.poll(rows(SPEC, uptime, {3: 2}))
    assert s.tables_read == 2  # the second and third polls each checked


def test_up_then_no_reading_then_down_is_a_change_to_down():
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    assert s.poll(rows(SPEC, 300, {3: 5}, {3: 250})) == []
    assert s.poll(rows(SPEC, 500, {3: 2}, {3: 450})) == [(2, 3, "down")]
    assert s.released == [(2, 3, "link-down")]


def test_a_reboot_keeps_the_known_state_so_a_port_still_down_after_it_is_no_change():
    s = Script()
    s.poll(rows(SPEC, 100_000, {3: 2}))
    s.poll(rows(SPEC, 500, {3: 2}, {3: 400}))  # rebooted: a new baseline
    assert s.poll(rows(SPEC, 700, {3: 2}, {3: 400})) == []
    assert s.poll(rows(SPEC, 900, {}, {3: 850})) == [(2, 3, "up")]


# --- a switch or all switches that stay away are logged again and again, and once at the end ---

def messages(caplog, level=None):
    return [r.getMessage() for r in caplog.records if level is None or r.levelno == level]


def test_a_switch_that_stays_away_is_logged_at_the_start_every_interval_and_at_the_end(caplog):
    caplog.set_level(logging.INFO)
    s = Script(specs=(SPEC, OTHER))
    s.poll(rows(SPEC, 100, {}), rows(OTHER, 100, {}))
    step = OUTAGE_LOG_SECONDS / 3
    for _ in range(7):  # polls `step` seconds apart: logged at the 1st, 4th and 7th, 0, 1 and 2 intervals in
        s.poll(TimeoutError("no answer"), rows(OTHER, 100, {}), seconds=step)
    away = [m for m in messages(caplog, logging.WARNING) if m.startswith("switch 2")]
    assert len(away) == 3
    assert "TimeoutError" in away[0] and "no complete reading" in away[0]
    assert f"for {duration(OUTAGE_LOG_SECONDS)}" in away[1] and "TimeoutError" in away[1]
    assert f"for {duration(2 * OUTAGE_LOG_SECONDS)}" in away[2]
    s.poll(rows(SPEC, 900, {}), rows(OTHER, 100, {}), seconds=step)
    ended = [m for m in messages(caplog, logging.INFO) if m.startswith("switch 2")]
    assert ended == [f"switch 2: answering again after {duration(7 * step)}"]
    assert not [m for m in messages(caplog) if m.startswith("switch 1")]


def test_the_library_snmp_error_gives_its_text_and_says_a_timeout_looks_like_a_wrong_community(caplog):
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    s.poll(SnmpError("snmpget exited 1 for 192.0.2.1: Timeout: No Response from 192.0.2.1."))
    assert "SnmpError: snmpget exited 1 for 192.0.2.1: Timeout: No Response from 192.0.2.1." in caplog.text
    assert "a switch that is down and a wrong community look the same" in caplog.text


def test_an_snmp_error_that_is_not_a_timeout_does_not_get_the_timeout_hint(caplog):
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    s.poll(SnmpError("net-snmp not installed: 'snmpget' is not on PATH"))
    assert "not installed" in caplog.text and "wrong community" not in caplog.text


def test_the_reason_is_only_the_type_for_any_other_exception_and_the_text_for_our_own(caplog):
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    s.poll(RuntimeError("snmpget -c hunter2 failed"))
    s.poll(rows(SPEC, 300, {}, drop=(1,)), seconds=OUTAGE_LOG_SECONDS)
    text = caplog.text
    assert "RuntimeError" in text and "hunter2" not in text
    assert "PollError" in text and "values missing" in text


def test_a_wall_clock_that_jumps_does_not_change_the_outage_rhythm_or_lengths(caplog):
    caplog.set_level(logging.INFO)
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    half = OUTAGE_LOG_SECONDS / 2
    s.poll(TimeoutError("a"), seconds=half)
    s.now -= 3600  # ntp steps the clock back an hour
    s.poll(TimeoutError("a"), seconds=half)
    s.now += 7200
    s.poll(TimeoutError("a"), seconds=half)
    s.poll(rows(SPEC, 900, {}), seconds=half)
    assert f"switch 2: still no complete reading for {duration(OUTAGE_LOG_SECONDS)}" in caplog.text
    assert f"switch 2: answering again after {duration(OUTAGE_LOG_SECONDS + half)}" in caplog.text


def test_no_switch_read_at_all_is_an_error_in_the_same_rhythm_and_its_end_is_logged(caplog):
    caplog.set_level(logging.INFO)
    s = Script(specs=(SPEC, OTHER))
    s.poll(rows(SPEC, 100, {}), rows(OTHER, 100, {}))
    half = OUTAGE_LOG_SECONDS / 2
    for _ in range(5):  # logged at 0, 1 and 2 intervals in
        s.poll(TimeoutError("a"), TimeoutError("b"), seconds=half)
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 3 and all(m.startswith("no switch has been read for") for m in errors)
    assert [m.split(" for ")[1].split(";")[0] for m in errors] == [
        duration(0), duration(OUTAGE_LOG_SECONDS), duration(2 * OUTAGE_LOG_SECONDS)]
    s.poll(rows(SPEC, 900, {}), TimeoutError("b"), seconds=half)
    ended = [m for m in messages(caplog, logging.INFO) if m.startswith("switches read again")]
    assert ended == [f"switches read again; none was read for {duration(5 * half)}"]


def test_one_switch_read_is_not_a_total_outage(caplog):
    s = Script(specs=(SPEC, OTHER))
    for _ in range(3):
        s.poll(TimeoutError("a"), rows(OTHER, 100, {}), seconds=OUTAGE_LOG_SECONDS)
    assert not messages(caplog, logging.ERROR)


def test_the_switch_that_stays_away_is_not_cleared_by_the_other_one_answering(caplog):
    s = Script(specs=(SPEC, OTHER))
    for _ in range(2):
        s.poll(TimeoutError("a"), rows(OTHER, 100, {}), seconds=OUTAGE_LOG_SECONDS / 2)
    assert len([m for m in messages(caplog, logging.WARNING) if m.startswith("switch 2")]) == 1


# --- nothing is lost, and nothing is published twice, when publish fails ---

def test_a_change_whose_publish_raised_is_reported_again_and_the_ones_before_it_are_not():
    s = Script()
    s.poll(rows(SPEC, 100, {}))
    sent = []

    def publish(record):
        if record["port"] == 4 and not sent.count("failed"):
            sent.append("failed")
            raise ConnectionError("broker")
        sent.append(record["port"])

    s.poller.publish = publish
    with pytest.raises(ConnectionError):
        s.poll(rows(SPEC, 300, {3: 2, 4: 2, 5: 2}, {3: 250, 4: 250, 5: 250}))
    assert sent == [3, "failed"]
    # the same reading again: ports 4 and 5 are still unreported, port 3 is not reported a second time
    assert s.poll(rows(SPEC, 500, {3: 2, 4: 2, 5: 2}, {3: 250, 4: 250, 5: 250})) == [(2, 4, "down"), (2, 5, "down")]
    assert sent == [3, "failed", 4, 5]
    assert s.released == [(2, 3, "link-down"), (2, 4, "link-down"), (2, 5, "link-down")]


def test_a_publish_that_raised_does_not_hide_a_bounce_on_the_next_reading():
    s = Script()
    s.poll(rows(SPEC, 100, {}, {3: 50}))
    s.poller.publish = lambda record: (_ for _ in ()).throw(ConnectionError("broker"))
    with pytest.raises(ConnectionError):
        s.poll(rows(SPEC, 300, {3: 2}, {3: 250}))
    s.poller.publish = s.published.append
    # the port came back before the next poll: against what was last reported (up) it is a bounce
    assert s.poll(rows(SPEC, 500, {}, {3: 400})) == [(2, 3, "bounced")]
