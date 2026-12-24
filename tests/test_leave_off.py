"""The first half of a power cycle alone (snmp_switch.leave_off): the test tool that proves the switch poller's
finisher on a live gateway, and its way back by hand. Every refusal sends nothing to the switch."""

import logging
import subprocess
import textwrap
import time
import types

import pytest
from django.core.cache import caches
from django.test import override_settings
from netgear_switch.virtual.server import VirtualSwitch

from snmp_switch import leave_off, owed, policy, release, switches, views
from snmp_switch.leave_off import Refused, ReleaseFailed, SwitchFailed
from snmp_switch.management.commands import switch_poller
from snmp_switch.switches import PoeNotABoardPort, PortRef

REAL_SLEEP = time.sleep


@pytest.fixture()
def site(tmp_path, monkeypatch):
    """Switch 2 as a virtual GSM7228PS behind the switches file, its port 5 on; an empty store with a poller that has
    just finished a poll; the board pages' lines in `site.told`, the leases released in `site.released`, and the
    switch's writes in `site.sent`."""
    for k in [k for k in __import__("os").environ if k.startswith(("SNMP_SWITCH_", "FPGAS_SWITCH"))]:
        monkeypatch.delenv(k)
    caches["poe-rate-limit"].clear()
    vs = VirtualSwitch("gsm7228ps")
    vs.start()
    cfg = tmp_path / "switches.yml"
    cfg.write_text(textwrap.dedent(f"""
        switches:
          - index: 2
            model: s3300
            mgmt_host: {vs.host}:{vs.port}
            access_ports: 24
            gateway_trunk_port: 51
            downstream_trunk_ports: []
            house_uplink_port: 52
    """))
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(cfg))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_2", vs.community)
    spec = switches.configured_specs()[0]

    class Site:
        told, released, sent, powers = [], [], [], []
        ref = PortRef(2, 5, spec)

        @staticmethod
        def state():
            return switches.open_port(Site.ref).state()

    real_set = switches.LibraryPort.set

    def recorded_set(self, on):
        Site.sent.append((self.port, on))
        return real_set(self, on)

    monkeypatch.setattr(switches.LibraryPort, "set", recorded_set)
    monkeypatch.setattr(views, "tell_board_page",
                        lambda ref, line, power=None: Site.told.append((ref.port, line)) or Site.powers.append(power))
    monkeypatch.setattr(release, "release_port_lease",
                        lambda switch, port, cause: Site.released.append((port, cause))
                        or release.Release(release.Released.RELEASED))
    assert switches.open_port(Site.ref).state() == "on"
    Site.sent.clear()
    owed.stamp_poller([Site.ref])
    with override_settings(SNMP_SWITCH_LEASE_RELEASE=True):
        yield Site
    vs.stop()


def claimed(ref):
    return caches["poe-rate-limit"].get(policy._claim_key(ref)) is not None


def locked(ref):
    return caches["poe-rate-limit"].get(owed.lock_key(ref)) is not None


# --- leave_off ------------------------------------------------------------------------------------------------------

def test_leave_off_switches_the_port_off_and_leaves_its_on_to_the_poller(site, caplog):
    with caplog.at_level(logging.WARNING, "snmp_switch.leave_off"):
        done = leave_off.leave_off(2, 5, "finisher test")
    assert site.state() == "off" and site.sent == [(5, False)]
    rec = owed.owed(site.ref)
    assert rec == {"due": done["due"], "by": "finisher test", "id": done["id"], "off_at": done["off_at"]}
    assert done["due"] - done["off_at"] == pytest.approx(views.OFF_SECONDS, abs=1e-6)  # a Reset's, without it
    assert done["ref"] == site.ref
    assert not claimed(site.ref) and not locked(site.ref)  # switch_on() is not held up
    assert site.released == [(5, "power-cycle")]
    assert site.told == [(5, f"snmp: set power off at {owed.clock(done['off_at'])}; on due at "
                             f"{owed.clock(done['due'])}, from the switch poller (finisher test)")]
    assert "left off (finisher test)" in caplog.text


@override_settings(SNMP_SWITCH_OWED_ON_FINISHER=True)
def test_with_the_finisher_setting_the_on_is_due_when_a_resets_would_be(site):
    done = leave_off.leave_off(2, 5, "finisher test")
    assert done["due"] - done["off_at"] == pytest.approx(policy.hold_after(False), abs=1e-6)


def test_the_poller_switches_on_the_port_it_left_off(site):
    done = leave_off.leave_off(2, 5, "finisher test")
    assert owed.finish([site.ref], switches.open_port, lambda ref, line, power=None: None,
                       now=done["due"] + owed.FINISH_AFTER - 1) == []  # not yet: the cycle's own on comes first
    assert site.state() == "off"
    assert owed.finish([site.ref], switches.open_port, lambda ref, line, power=None: None,
                       now=done["due"] + owed.FINISH_AFTER) == [(site.ref, "on")]
    assert site.state() == "on" and owed.owed(site.ref) is None


def test_leave_off_refuses_when_no_poller_has_stamped(site):
    caches["poe-rate-limit"].delete(owed.POLLER_KEY)
    with pytest.raises(Refused, match="switch poller has not finished a poll of switch 2 port 5 in the last 10 s"):
        leave_off.leave_off(2, 5, "finisher test")
    assert site.sent == [] and owed.owed(site.ref) is None and not claimed(site.ref)


def test_leave_off_refuses_when_the_pollers_stamp_is_older_than_asked(site):
    owed.stamp_poller([site.ref], owed.now() - 31)
    with pytest.raises(Refused, match="last 30 s"):
        leave_off.leave_off(2, 5, "finisher test", poller_max_age=30)
    assert site.sent == []
    owed.stamp_poller([site.ref], owed.now() - 29)
    leave_off.leave_off(2, 5, "finisher test", poller_max_age=30)
    assert site.sent == [(5, False)]


def test_leave_off_refuses_a_port_that_already_owes_an_on(site):
    rec = owed.record(site.ref, 10, "reset")
    with pytest.raises(Refused, match="already owes an on"):
        leave_off.leave_off(2, 5, "finisher test")
    assert site.sent == [] and owed.owed(site.ref) == rec and not claimed(site.ref)


def test_leave_off_refuses_a_claimed_port_and_leaves_the_claim(site):
    assert policy.seconds_until_toggle_allowed(site.ref, leaves_on=True) == 0  # a Reset a moment ago
    with pytest.raises(Refused, match="is claimed"):
        leave_off.leave_off(2, 5, "finisher test")
    assert site.sent == [] and owed.owed(site.ref) is None and claimed(site.ref)


def test_leave_off_refuses_a_locked_port_and_gives_its_claim_back(site):
    with owed.lock(site.ref) as held:
        assert held
        with pytest.raises(Refused, match="being switched at this moment"):
            leave_off.leave_off(2, 5, "finisher test")
    assert site.sent == [] and owed.owed(site.ref) is None and not claimed(site.ref)


def test_the_off_lasts_from_the_switchs_answer_however_slow(site, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(owed, "now", lambda: clock[0])
    monkeypatch.setattr(owed.time, "time", lambda: clock[0])
    owed.stamp_poller([site.ref])  # a poll just now, by the same clock
    real_set = switches.LibraryPort.set

    def slow_set(self, on):
        clock[0] += 8  # the switch takes 8 s to answer the off
        return real_set(self, on)
    monkeypatch.setattr(switches.LibraryPort, "set", slow_set)
    done = leave_off.leave_off(2, 5, "finisher test")
    assert done["off_at"] == 1_000_008.0 and done["due"] == 1_000_008.0 + views.OFF_SECONDS
    assert owed.owed(site.ref)["due"] == done["due"]  # the record the poller reads, too


def test_leave_off_refuses_without_a_switch(site):
    with pytest.raises(Refused, match="no switch named"):
        leave_off.leave_off(None, 5, "finisher test")
    assert site.sent == []


def test_leave_off_refuses_the_legacy_switch(monkeypatch):
    """The legacy single switch has no index, so no port of it can be named here (and it has no poller)."""
    for k in [k for k in __import__("os").environ if k.startswith(("SNMP_SWITCH_", "FPGAS_SWITCH"))]:
        monkeypatch.delenv(k)
    caches["poe-rate-limit"].clear()
    owed.stamp_poller([switches.PortRef(None, 9)])
    monkeypatch.setenv("SNMP_SWITCH_HOST", "192.0.2.2")
    with pytest.raises(switches.PoeRequestError, match="'switch' is not accepted"):
        leave_off.leave_off(1, 9, "finisher test")
    with pytest.raises(switches.PoeRequestError, match="'switch' is not accepted"):
        leave_off.switch_on(1, 9, "by hand")


def test_leave_off_refuses_a_port_that_is_not_an_access_port(site):
    with pytest.raises(PoeNotABoardPort):
        leave_off.leave_off(2, 51, "finisher test")  # the trunk to the gateway
    assert site.sent == []


def test_an_off_the_switch_did_not_answer_keeps_the_record_for_the_poller(site, monkeypatch):
    def no_answer(self, on):
        site.sent.append((self.port, on))
        raise TimeoutError("no answer")
    monkeypatch.setattr(switches.LibraryPort, "set", no_answer)
    with pytest.raises(SwitchFailed, match="did not answer the off"):
        leave_off.leave_off(2, 5, "finisher test")
    assert owed.owed(site.ref)["by"] == "finisher test"  # the poller reads the port and switches it on
    assert not claimed(site.ref) and not locked(site.ref)
    assert site.told == [] and site.released == []


def test_an_off_the_switch_refused_keeps_the_record_for_the_poller_to_remove(site, monkeypatch):
    monkeypatch.setattr(switches.LibraryPort, "set", lambda self, on: "on")
    with pytest.raises(SwitchFailed, match="answered 'on' to the off"):
        leave_off.leave_off(2, 5, "finisher test")
    assert owed.owed(site.ref) is not None and not claimed(site.ref)
    assert owed.finish([site.ref], switches.open_port, lambda ref, line, power=None: None,
                       now=owed.now() + 60) == [(site.ref, "was-on")]


# --- switch_on ------------------------------------------------------------------------------------------------------

def test_switch_on_switches_on_and_removes_the_owed_on(site):
    done = leave_off.leave_off(2, 5, "finisher test")
    site.told.clear()
    back = leave_off.switch_on(2, 5, "finisher test aborted")
    assert site.state() == "on" and site.sent == [(5, False), (5, True)]
    assert owed.owed(site.ref) is None
    assert back["owed"]["id"] == done["id"] and back["ref"] == site.ref
    assert claimed(site.ref) and not locked(site.ref)  # held after the on, as after a /power on
    assert site.told == [(5, f"snmp: set power on at {owed.clock(back['at'])}, by hand (finisher test aborted)")]


def test_switch_on_works_with_no_poller_and_no_record(site):
    caches["poe-rate-limit"].delete(owed.POLLER_KEY)  # the way back when the finisher did not come
    switches.open_port(site.ref).set(False)
    back = leave_off.switch_on(2, 5, "by hand")
    assert site.state() == "on" and back["owed"] is None


def test_switch_on_refuses_a_claimed_port(site):
    assert policy.seconds_until_toggle_allowed(site.ref, leaves_on=False) == 0  # a /power off a moment ago
    with pytest.raises(Refused, match="is claimed"):
        leave_off.switch_on(2, 5, "by hand")
    assert site.sent == []


def test_switch_on_refuses_a_locked_port_and_gives_its_claim_back(site):
    with owed.lock(site.ref):
        with pytest.raises(Refused, match="being switched at this moment"):
            leave_off.switch_on(2, 5, "by hand")
    assert site.sent == [] and not claimed(site.ref)


def test_switch_on_refuses_without_a_switch_or_off_an_access_port(site):
    with pytest.raises(Refused, match="no switch named"):
        leave_off.switch_on(None, 5, "by hand")
    with pytest.raises(PoeNotABoardPort):
        leave_off.switch_on(2, 52, "by hand")  # the house uplink
    assert site.sent == []


def test_an_on_the_switch_did_not_confirm_keeps_the_record_and_gives_the_claim_back(site, monkeypatch):
    leave_off.leave_off(2, 5, "finisher test")
    monkeypatch.setattr(switches.LibraryPort, "set", lambda self, on: "off")
    with pytest.raises(SwitchFailed, match="answered 'off' to the on"):
        leave_off.switch_on(2, 5, "by hand")
    assert owed.owed(site.ref) is not None and not claimed(site.ref) and not locked(site.ref)


# --- the poller's stamp ---------------------------------------------------------------------------------------------

def test_the_poller_stamps_each_poll_whose_owed_ons_were_checked(site):
    caches["poe-rate-limit"].delete(owed.POLLER_KEY)
    assert not owed.poller_alive(10)
    switch_poller.finisher([site.ref.spec])()
    assert owed.poller_alive(10) and owed.poller_alive(10, site.ref)


def test_leave_off_refuses_a_port_the_running_poller_does_not_cover(site):
    """The poller reads the switches file once, at its start: a port it did not poll has no finisher."""
    owed.stamp_poller([switches.PortRef(2, 6, site.ref.spec)])
    assert owed.poller_alive(10) and not owed.poller_alive(10, site.ref)
    with pytest.raises(Refused, match="has not finished a poll of switch 2 port 5"):
        leave_off.leave_off(2, 5, "finisher test")
    assert site.sent == [] and owed.owed(site.ref) is None


def test_every_port_leave_off_accepts_is_one_the_poller_finishes(site, monkeypatch):
    """The ports leave_off accepts (requested_port's access ports) are the ports the poller's finisher goes through
    (board_ports): the port it left off is switched on by the poller's own finisher, with the poller's own clients."""
    spec = site.ref.spec
    accepted = []
    for port in range(1, 60):
        try:
            accepted.append(switches.requested_port({"port": port, "switch": 2}))
        except (switches.PoeNotABoardPort, switches.PoeRequestError):
            pass
    finished, real_finish = [], owed.finish
    monkeypatch.setattr(owed, "finish", lambda refs, *a, **k: finished.extend(refs) or [])
    switch_poller.finisher([spec])()
    assert accepted and sorted(r.port for r in accepted) == sorted(r.port for r in finished)
    monkeypatch.setattr(owed, "finish", real_finish)  # not undo(): that would undo the fixture's too
    # and end to end: the poller's own finisher switches on the port leave_off left off, once it is late
    done = leave_off.leave_off(2, 5, "finisher test")
    monkeypatch.setattr(owed.time, "time", lambda: done["due"] + owed.FINISH_AFTER)
    switch_poller.finisher([spec])()
    assert site.state() == "on" and owed.owed(site.ref) is None


def test_a_poll_whose_owed_ons_failed_does_not_stamp(site, monkeypatch):
    caches["poe-rate-limit"].delete(owed.POLLER_KEY)

    def broken(*args, **kwargs):
        raise RuntimeError("store gone")
    monkeypatch.setattr(owed, "finish", broken)
    switch_poller.finisher([site.ref.spec])()
    assert not owed.poller_alive(10)


def test_a_stamp_from_the_future_is_not_a_live_poller(site):
    owed.stamp_poller([site.ref], owed.now() + 60)
    assert not owed.poller_alive(10)


def test_a_stamp_of_the_old_shape_is_not_a_live_poller(site):
    caches["poe-rate-limit"].set(owed.POLLER_KEY, owed.now())  # a bare time, as no poller of this version writes
    assert not owed.poller_alive(10)


def test_record_reads_under_the_lock_refuse_when_the_store_does_not_answer(site, monkeypatch):
    store = caches["poe-rate-limit"]
    real_get = store.get

    def broken(key, *args, **kwargs):
        if key == owed.record_key(site.ref):
            raise ConnectionError("redis gone")  # the record's read alone: the claim and the lock still work
        return real_get(key, *args, **kwargs)
    monkeypatch.setattr(store, "get", broken)
    with pytest.raises(switches.PoeConfigError, match="not answering"):
        leave_off.leave_off(2, 5, "finisher test")
    with pytest.raises(switches.PoeConfigError, match="not answering"):
        leave_off.switch_on(2, 5, "by hand")
    assert site.sent == [] and not claimed(site.ref) and not locked(site.ref)


def test_a_store_that_does_not_answer_refuses_rather_than_says_dead_or_alive(site, monkeypatch):
    class Broken:
        def get(self, key):
            raise ConnectionError("redis gone")
    monkeypatch.setattr(owed, "_store", lambda: Broken())
    with pytest.raises(switches.PoeConfigError, match="not answering"):
        owed.poller_alive(10)


# --- owed_on --------------------------------------------------------------------------------------------------------

def test_owed_on_reads_the_record_and_sends_nothing(site):
    assert leave_off.owed_on(2, 5) is None
    done = leave_off.leave_off(2, 5, "finisher test")
    site.sent.clear()
    assert leave_off.owed_on(2, 5) == {"due": done["due"], "by": "finisher test", "id": done["id"],
                                       "off_at": done["off_at"]}
    assert site.sent == []


def test_owed_on_keeps_the_same_bounds(site):
    with pytest.raises(Refused, match="no switch named"):
        leave_off.owed_on(None, 5)
    with pytest.raises(PoeNotABoardPort):
        leave_off.owed_on(2, 51)


def test_owed_on_refuses_when_the_store_does_not_answer(site, monkeypatch):
    class Broken:
        def get(self, key):
            raise ConnectionError("redis gone")
    monkeypatch.setattr(owed, "_store", lambda: Broken())
    with pytest.raises(switches.PoeConfigError, match="not answering"):
        leave_off.owed_on(2, 5)


# --- what a board page can state (site issues 303 to 305) ----------------------------------------------------------

def test_leave_off_and_switch_on_by_hand_tell_the_power_as_data_and_keep_the_cycle(site):
    done = leave_off.leave_off(2, 5, "finisher test")
    assert site.powers == [{"event": "off", "at": done["off_at"], "due": done["due"]}]
    assert owed.owed(site.ref)["off_at"] == done["off_at"]
    back = leave_off.switch_on(2, 5, "by hand")
    assert site.powers[-1] == {"event": "on", "at": back["at"], "by": "hand"}
    assert owed.last_cycle(site.ref) == {"off_at": done["off_at"], "on_at": back["at"], "by": "hand",
                                         "why": "finisher test", "id": done["id"]}


def test_switch_on_with_no_owed_on_keeps_no_cycle_and_ends_an_earlier_one(site):
    owed.finished(site.ref, {"by": "reset", "id": "abc", "off_at": 1.0}, 2.0, owed.BY_RESET)
    switches.open_port(site.ref).set(False)
    leave_off.switch_on(2, 5, "by hand")
    assert owed.last_cycle(site.ref) is None  # a person decided the power since: the earlier on is old news


def test_an_on_by_hand_the_switch_did_not_confirm_keeps_nothing(site, monkeypatch):
    leave_off.leave_off(2, 5, "finisher test")
    monkeypatch.setattr(switches.LibraryPort, "set", lambda self, on: "off")
    with pytest.raises(SwitchFailed):
        leave_off.switch_on(2, 5, "by hand")
    assert owed.last_cycle(site.ref) is None and owed.owed(site.ref) is not None


# --- the lease release: waited for, and a release that did not finish said loudly ----------------------------------

def real_release(monkeypatch, run):
    """The real release.release_port_lease, its script replaced by `run`; a release started in the background fails
    the test."""
    monkeypatch.setattr(release, "release_port_lease", REAL_RELEASE)

    def background(*args, **kwargs):
        raise AssertionError("the release was started in the background")
    # release's own view of subprocess: the switch library's commands still run
    monkeypatch.setattr(release, "subprocess", types.SimpleNamespace(
        run=run, Popen=background, TimeoutExpired=subprocess.TimeoutExpired))


REAL_RELEASE = release.release_port_lease


def test_leave_off_returns_only_once_the_release_script_has_finished(site, monkeypatch):
    """In a command, a release still running when it returns ends with the process (a transient unit's cgroup): the
    lease gone, but neither logged nor published. So leave_off waits for the script."""
    events = []

    def run(argv, **kwargs):
        assert argv[-3:] == ["v2205", "--cause", "power-cycle"] and kwargs["timeout"] == release.TIMEOUT
        REAL_SLEEP(0.3)
        events.append("release finished")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    real_release(monkeypatch, run)
    done = leave_off.leave_off(2, 5, "finisher test")
    events.append("returned")
    assert events == ["release finished", "returned"]
    assert site.told and site.sent == [(5, False)] and done["due"] > done["off_at"]


def test_a_release_whose_record_was_not_published_breaks_leave_offs_promise_loudly(site, monkeypatch):
    """The site counts a power cut only from the release's record: the lease is gone, the record lost."""
    said = "released, but not published: v2205: released 2, but 1 lease record(s) not published"
    real_release(monkeypatch, lambda argv, **kwargs: types.SimpleNamespace(returncode=3, stdout="", stderr=said))
    with pytest.raises(ReleaseFailed) as e:
        leave_off.leave_off(2, 5, "finisher test")
    words = str(e.value)
    assert "was switched off at " in words and "owes an on" in words
    assert "the switch poller switches it on at about" in words and "unless it is switched on before" in words
    assert "Its lease is released, but the record of the release was not published" in words
    assert "so the site will not count this as a power cut" in words and said in words
    assert owed.owed(site.ref) is not None and not claimed(site.ref) and not locked(site.ref)


@pytest.mark.parametrize("run_result, words", [
    (types.SimpleNamespace(returncode=1, stdout="", stderr="failed: v2205: still leased after release"),
     "the release script exited 1: failed: v2205: still leased after release"),
    (subprocess.TimeoutExpired(["sudo"], release.TIMEOUT), f"did not finish in {release.TIMEOUT} s"),
    (OSError("sudo: not found"), "did not run: sudo: not found"),
])
def test_a_release_that_did_not_finish_is_said_loudly_with_the_port_left_to_the_poller(site, monkeypatch,
                                                                                       run_result, words):
    def run(argv, **kwargs):
        if isinstance(run_result, Exception):
            raise run_result
        return run_result
    real_release(monkeypatch, run)
    with pytest.raises(ReleaseFailed) as e:
        leave_off.leave_off(2, 5, "finisher test")
    assert words in str(e.value) and "the switch poller switches it on at about" in str(e.value)
    assert "But its lease release did not finish" in str(e.value) and "was switched off at " in str(e.value)
    assert site.sent == [(5, False)] and site.state() == "off"  # the off happened
    assert owed.owed(site.ref) is not None  # the poller still owes it its on
    assert site.told and "from the switch poller" in site.told[-1][1]  # the board page was told of the off
    assert not claimed(site.ref) and not locked(site.ref)


def test_leave_off_refuses_on_a_host_that_does_not_release_leases(site):
    with override_settings(SNMP_SWITCH_LEASE_RELEASE=False):
        with pytest.raises(Refused, match="does not release leases"):
            leave_off.leave_off(2, 5, "finisher test")
    assert site.sent == [] and owed.owed(site.ref) is None and not claimed(site.ref)
