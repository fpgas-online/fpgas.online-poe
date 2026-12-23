"""A Reset where the switch poller finishes owed ons (SNMP_SWITCH_OWED_ON_FINISHER): the power is off for
SNMP_SWITCH_ON_AFTER_OFF, the answer comes after the off, and the on is done by a thread of the process."""

import logging
import re
import threading
import time
import types

import pytest
from django.core.cache import caches
from django.test import override_settings

from snmp_switch import owed, switches, views
from tests.test_owed_on import REF, finish, post, site  # noqa: F401  (site: the fixture)

TIME = r"\d\d:\d\d:\d\d UTC"
REAL_LATER, REAL_SLEEP = views._later, time.sleep  # before any fixture replaces them


@pytest.fixture()
def later(site, monkeypatch):  # noqa: F811
    """The setting on; the ons left for later are kept in `site.later` instead of run in a thread; sleeps recorded in
    `site.slept`."""
    site.later, site.slept = [], []
    monkeypatch.setattr(views, "_later", site.later.append)
    monkeypatch.setattr(views.time, "sleep", site.slept.append)
    with override_settings(SNMP_SWITCH_OWED_ON_FINISHER=True):
        yield site


def claim_ttl():
    store = caches["poe-rate-limit"]
    return store.get("snmp_switch:toggle:legacy:9") - time.time()


def test_a_reset_answers_after_the_off_and_leaves_the_on_for_later(later):
    r = post("/toggle", {"port": "9"})
    assert (r.status_code, r.json()) == (200, {"9": ["off", "pending"]})
    assert later.sent == [("9", "off")] and later.state["9"] == "off"
    rec = owed.owed(REF)
    assert rec is not None and 9 <= rec["due"] - time.time() <= 10  # SNMP_SWITCH_ON_AFTER_OFF, 10 s by default
    assert caches["poe-rate-limit"].get(owed.lock_key(REF)) is None  # the lock is not held through the off
    assert 69 <= claim_ttl() <= 70  # the off and the hold after a switch on
    assert len(later.later) == 1
    assert len(later.told) == 1
    assert re.fullmatch(f"snmp: set power off at {TIME}; on due at {TIME}", later.told[0][1])


def test_the_on_comes_at_its_time_and_is_told_with_its_time(later):
    post("/toggle", {"port": "9"})
    later.slept.clear()
    later.later[0]()
    assert 9 <= later.slept[0] <= 10  # it waited until the on was due
    assert later.sent == [("9", "off"), ("9", "on")] and later.state["9"] == "on"
    assert owed.owed(REF) is None
    assert re.fullmatch(f"snmp: set power on at {TIME}, by the Reset", later.told[-1][1])


def test_the_off_lasts_the_setting(later):
    with override_settings(SNMP_SWITCH_ON_AFTER_OFF=7):
        post("/toggle", {"port": "9"})
        assert 6 <= owed.owed(REF)["due"] - time.time() <= 7
        assert 66 <= claim_ttl() <= 67


def test_a_process_that_dies_during_the_off_leaves_the_on_to_the_poller(later):
    post("/toggle", {"port": "9"})  # the thread never runs: the worker was killed
    due = owed.owed(REF)["due"]
    assert finish(later, now=due + owed.FINISH_AFTER - 1) == []
    assert finish(later, now=due + owed.FINISH_AFTER) == [(REF, "on")]
    assert later.state["9"] == "on"


def test_a_deliberate_off_during_the_off_is_not_undone(later):
    post("/toggle", {"port": "9"})
    caches["poe-rate-limit"].delete("snmp_switch:toggle:legacy:9")  # the hold is over (or an operator cleared it)
    assert post("/power", {"port": 9, "on": False}).json()["state"] == "off"
    later.sent.clear()
    later.later[0]()
    assert later.sent == [] and later.state["9"] == "off"


def test_a_person_cannot_switch_the_port_during_the_off(later):
    post("/toggle", {"port": "9"})
    r = post("/power", {"port": 9, "on": True})
    assert r.status_code == 429 and r.json()["reason"] == "held"


def test_an_on_that_is_not_confirmed_is_left_to_the_poller_and_said(later):
    post("/toggle", {"port": "9"})
    later.fail_on = TimeoutError("no answer")
    later.later[0]()
    assert later.state["9"] == "off" and owed.owed(REF) is not None
    assert caches["poe-rate-limit"].get("snmp_switch:toggle:legacy:9") is None  # Reset can be pressed again at once
    assert re.fullmatch(f"snmp: the switch did not confirm switching the power back on at {TIME}; the switch "
                        f"poller tries again", later.told[-1][1])
    later.fail_on = None
    assert finish(later, now=time.time() + 60) == [(REF, "on")]


def test_the_on_is_left_to_whoever_holds_the_lock(later, caplog):
    post("/toggle", {"port": "9"})
    later.sent.clear()
    with owed.lock(REF), caplog.at_level(logging.WARNING, "snmp_switch.views"):
        later.later[0]()
    assert later.sent == [] and owed.owed(REF) is not None
    assert "left to whoever holds the port's lock" in caplog.text


def test_an_off_the_switch_did_not_take_is_answered_at_once_as_before(later, monkeypatch):
    real = switches.snmp_set_state

    async def off_fails(state, **params):
        if state == "2":
            raise TimeoutError("no answer")
        return await real(state, **params)
    monkeypatch.setattr(switches, "snmp_set_state", off_fails)
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 502 and "may or may not have restarted" in r.json()["error"]
    assert later.later == [] and later.sent == [("9", "on")]
    assert owed.owed(REF) is None


def test_the_sites_own_cycle_stays_in_its_call_with_the_longer_off(later):
    assert views.cycle_port(None, 9, "why") == ["off", "on"]
    assert later.later == [] and 10 in later.slept
    assert owed.owed(REF) is None
    lines = [line for _, line in later.told]
    assert lines[0] == "snmp: power cycle: why"
    assert re.fullmatch(f"snmp: set power off at {TIME}; on due at {TIME}", lines[1])
    assert re.fullmatch(f"snmp: set power on at {TIME}, by the site.s power cycle \\(why\\)", lines[2])


def test_without_the_setting_a_reset_is_as_before(site):  # noqa: F811
    slept = []
    views.time.sleep = slept.append  # the fixture's monkeypatch puts it back
    assert post("/toggle", {"port": "9"}).json() == {"9": ["off", "on"]}
    assert slept == [views.OFF_SECONDS]


def test_the_on_later_runs_in_a_thread_the_interpreter_waits_for(later, monkeypatch):
    monkeypatch.setattr(views.time, "sleep", REAL_SLEEP)
    started = []

    def spy(fn):
        thread = REAL_LATER(fn)
        started.append(thread)
        return thread
    monkeypatch.setattr(views, "_later", spy)
    with override_settings(SNMP_SWITCH_OWED_ON_FINISHER=True, SNMP_SWITCH_ON_AFTER_OFF=1):
        assert post("/toggle", {"port": "9"}).json() == {"9": ["off", "pending"]}
        thread, = started
        assert isinstance(thread, threading.Thread) and not thread.daemon
        thread.join(10)
        assert not thread.is_alive()
    assert owed.owed(REF) is None


def test_retry_after_is_capped_at_the_off_and_the_hold(later):
    caches["poe-rate-limit"].add("snmp_switch:toggle:legacy:9", time.time() + 86400, timeout=60)
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 429 and r["Retry-After"] == "70"


def test_a_setting_that_is_not_true_or_false_refuses(site):  # noqa: F811
    with override_settings(SNMP_SWITCH_OWED_ON_FINISHER="yes"):
        r = post("/toggle", {"port": "9"})
    assert r.status_code == 503 and "SNMP_SWITCH_OWED_ON_FINISHER must be True or False" in r.json()["error"]
    assert site.sent == []


# --- every 429 says why, for the pages: "held" (the hold after a switch) or "locked" (being switched now) ---------

def test_a_reset_inside_the_hold_says_held(site):  # noqa: F811
    post("/toggle", {"port": "9"})
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 429 and r.json()["reason"] == "held" and "was switched a moment ago" in r.json()["error"]


def test_a_reset_on_a_locked_port_says_locked(site):  # noqa: F811
    with owed.lock(REF):
        r = post("/toggle", {"port": "9"})
    assert (r.status_code, r.json()["reason"], r["Retry-After"]) == (429, "locked", str(owed.BUSY_RETRY_SECONDS))


def test_power_says_held_or_locked(site):  # noqa: F811
    with owed.lock(REF):
        r = post("/power", {"port": 9, "on": False})
    assert r.status_code == 429 and r.json()["reason"] == "locked"
    assert "is being switched at this moment" in r.json()["error"]
    assert post("/power", {"port": 9, "on": False}).status_code == 200
    r = post("/power", {"port": 9, "on": True})
    assert r.status_code == 429 and r.json()["reason"] == "held"


def test_the_page_lines_give_utc_whatever_the_gateways_zone(later, monkeypatch):
    monkeypatch.setenv("TZ", "Australia/Adelaide")
    time.tzset()
    try:
        post("/toggle", {"port": "9"})
        stamp = time.time()
        off_at = re.search(r"off at (\d\d:\d\d:\d\d) UTC", later.told[0][1]).group(1)
        assert off_at in {time.strftime("%H:%M:%S", time.gmtime(stamp - d)) for d in (0, 1)}
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_an_off_the_switch_was_slow_to_confirm_still_lasts_the_setting(later, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    real = switches.snmp_set_state

    async def slow_off(state, **params):
        if state == "2":
            clock[0] += 8  # the switch took 8 s to answer the off
        return await real(state, **params)
    monkeypatch.setattr(switches, "snmp_set_state", slow_off)
    post("/toggle", {"port": "9"})
    off_at = clock[0]
    assert owed.owed(REF)["due"] == off_at + 10  # counted from the answer, not from before the off
    line = later.told[0][1]
    assert line == f"snmp: set power off at {owed.clock(off_at)}; on due at {owed.clock(off_at + 10)}"
    later.slept.clear()
    later.later[0]()
    assert later.slept[0] == 10


def test_a_pending_on_whose_record_was_replaced_by_a_later_cycle_is_not_sent(later):
    post("/toggle", {"port": "9"})
    owed.record(REF, 10, "a later cycle")  # its own off pending: the first cycle's on must not cut it short
    later.sent.clear()
    later.later[0]()
    assert later.sent == [] and owed.owed(REF)["by"] == "a later cycle"


def test_link_inside_its_hold_says_held(site):  # noqa: F811
    port = types.SimpleNamespace(set_link=lambda enabled: "enabled" if enabled else "disabled")
    site_open = switches.open_port
    try:
        views.open_port = lambda ref: port
        assert post("/link", {"port": 9, "enabled": False}).status_code == 200
        r = post("/link", {"port": 9, "enabled": True})
    finally:
        views.open_port = site_open
    assert r.status_code == 429 and r.json()["reason"] == "held" and "the link of port 9" in r.json()["error"]
