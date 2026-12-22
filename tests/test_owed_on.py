"""The on a power cycle owes its port (snmp_switch.owed): recorded before the off, removed by the cycle's own on, and
done by the switch poller when the process that ran the cycle died in between. A person's /power always wins."""

import json
import logging
import time
import types

import pytest
from django.core.cache import caches
from django.test import Client

from snmp_switch import owed, switches, views
from snmp_switch.management.commands import switch_poller
from snmp_switch.switches import PortRef
from tests import policy

REF = PortRef(None, 9)  # the legacy single switch's port 9, which the site offers here
OTHER = PortRef(None, 8)


@pytest.fixture(autouse=True)
def site(monkeypatch):
    """The legacy switch with port 9 offered, its SNMP calls recorded in `switch.sent` and its port state in
    `switch.state`; no pause between off and on; an empty store; the board pages' lines in `switch.told`."""
    for k in [k for k in __import__("os").environ if k.startswith(("SNMP_SWITCH_", "FPGAS_SWITCH"))]:
        monkeypatch.delenv(k)
    caches["poe-rate-limit"].clear()
    policy.OFFERED.clear()
    policy.OFFERED.add((None, 9))
    policy.ASKED.clear()
    switch = types.SimpleNamespace(sent=[], state={"9": "on", "8": "on"}, told=[], fail_on=None)

    async def get_state(**params):
        return {"state": switch.state[params["port"]]}

    async def set_state(state, **params):
        on = state == "1"
        switch.sent.append((params["port"], "on" if on else "off"))
        if on and switch.fail_on is not None:
            raise switch.fail_on
        switch.state[params["port"]] = "on" if on else "off"
        return {"state": switch.state[params["port"]]}

    monkeypatch.setenv("SNMP_SWITCH_HOST", "192.0.2.2")
    monkeypatch.setattr(switches, "mk_params", dict)
    monkeypatch.setattr(switches, "snmp_get_state", get_state)
    monkeypatch.setattr(switches, "snmp_set_state", set_state)
    monkeypatch.setattr(views.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(views, "tell_board_page", lambda ref, line: switch.told.append((ref.port, line)))
    return switch


def finish(switch, now=None, refs=(REF, OTHER)):
    return owed.finish(refs, switches.open_port, lambda ref, line: switch.told.append((ref.port, line)), now=now)


def post(path, body):
    return Client().post(path, data=json.dumps(body), content_type="application/json")


class Killed(BaseException):
    """The process running a cycle dies: nothing after this point of the cycle runs."""


def die_after_off(monkeypatch):
    """The cycle's process dies once the switch has taken the off (an OOM kill, a gunicorn restart)."""
    real = views._off_and_on

    def off_then_die(ref, poe, lines):
        poe.set(False)
        raise Killed()
    monkeypatch.setattr(views, "_off_and_on", off_then_die)
    return real


# --- the record ----------------------------------------------------------------------------------------------------

def test_the_record_is_written_before_the_off(site, monkeypatch):
    seen = []
    real = switches.snmp_set_state

    async def set_state(state, **params):
        if state == "2":
            seen.append(owed.owed(REF))
        return await real(state, **params)
    monkeypatch.setattr(switches, "snmp_set_state", set_state)
    assert post("/toggle", {"port": "9"}).status_code == 200
    assert seen and seen[0]["by"] == "reset" and seen[0]["due"] <= time.time() + views.OFF_SECONDS


def test_a_cycle_whose_on_was_confirmed_owes_nothing(site):
    assert post("/toggle", {"port": "9"}).json() == {"9": ["off", "on"]}
    assert owed.owed(REF) is None
    assert views.cycle_port(None, 8, "why") == ["off", "on"]
    assert owed.owed(OTHER) is None


def test_a_cycle_whose_on_was_not_confirmed_keeps_its_record(site):
    site.fail_on = TimeoutError("no answer")
    assert post("/toggle", {"port": "9"}).status_code == 502
    assert owed.owed(REF) is not None


def test_a_cycle_that_cannot_record_its_on_sends_nothing_and_holds_nothing(site, monkeypatch):
    def broken(*a, **k):
        raise ConnectionError("redis is down")
    monkeypatch.setattr(caches["poe-rate-limit"], "set", broken)
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 503 and "not answering" in r.json()["error"]
    assert site.sent == []
    assert [k for k in caches["poe-rate-limit"]._cache if "toggle" in k] == []


# --- the process dies after the off: the poller switches the port on ---------------------------------------------

def test_a_cycle_whose_process_died_after_the_off_is_switched_on_by_the_poller(site, monkeypatch, caplog):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        views.cycle_port(None, 9, "why")
    assert site.state["9"] == "off" and owed.owed(REF) is not None
    due = owed.owed(REF)["due"]
    assert finish(site, now=due + 1) == []  # the cycle's own on comes first
    with caplog.at_level(logging.WARNING, "snmp_switch.owed"):
        assert finish(site, now=due + owed.FINISH_AFTER) == [(REF, "on")]
    assert site.state["9"] == "on" and owed.owed(REF) is None
    assert "switched on by the switch poller" in caplog.text
    assert site.told[-1][1].startswith("snmp: set power on at ") and "by the switch poller" in site.told[-1][1]
    assert finish(site, now=due + 60) == []  # once: the record is gone


def test_a_record_five_minutes_late_is_acted_on(site, monkeypatch):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    assert finish(site, now=owed.owed(REF)["due"] + 300) == [(REF, "on")]
    assert site.state["9"] == "on"


def test_a_port_already_on_is_left_alone_and_loses_its_record(site, monkeypatch):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    site.state["9"] = "on"  # switched on some other way
    site.sent.clear()
    assert finish(site, now=time.time() + 60) == [(REF, "was-on")]
    assert site.sent == [] and owed.owed(REF) is None


def test_past_the_bound_a_record_is_abandoned_loudly_and_the_port_left(site, monkeypatch, caplog):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    site.sent.clear()
    with caplog.at_level(logging.ERROR, "snmp_switch.owed"):
        assert finish(site, now=owed.owed(REF)["due"] + owed.GIVE_UP_AFTER + 1) == [(REF, "abandoned")]
    assert site.sent == [] and site.state["9"] == "off" and owed.owed(REF) is None
    assert "never came" in caplog.text and "may be off" in caplog.text
    assert site.told[-1] == (9, "snmp: the port may still be off: a power cycle's own on never came; press Reset")


def test_a_switch_that_does_not_answer_the_poller_keeps_the_record_for_the_next_poll(site, monkeypatch):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    site.fail_on = TimeoutError("no answer")
    assert finish(site, now=time.time() + 60) == []
    assert owed.owed(REF) is not None
    site.fail_on = None
    assert finish(site, now=time.time() + 62) == [(REF, "on")]


def test_the_poller_does_nothing_while_someone_holds_the_ports_lock(site, monkeypatch):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    with owed.lock(REF) as taken:
        assert taken
        assert finish(site, now=time.time() + 60) == []
    assert finish(site, now=time.time() + 60) == [(REF, "on")]


# --- the poller and a live cycle race: one on, and the visitor sees no error -------------------------------------

def test_a_poller_running_during_a_live_cycle_does_nothing(site, monkeypatch):
    raced, owed_then = [], []
    real = switches.LegacyPort.set

    def set_port(self, on):
        if not on:  # between the cycle's record and its off, the poller looks, far past the time
            owed_then.append(owed.owed(REF))
            raced.append(finish(site, now=time.time() + 600))
        return real(self, on)
    monkeypatch.setattr(switches.LegacyPort, "set", set_port)
    r = post("/toggle", {"port": "9"})
    assert (r.status_code, r.json()) == (200, {"9": ["off", "on"]})
    assert owed_then[0] is not None  # there was an owed on: only the cycle's lock kept the poller out
    assert raced == [[]]
    assert site.sent == [("9", "off"), ("9", "on")]  # one on
    assert owed.owed(REF) is None


def test_a_cycle_that_finds_the_poller_switching_the_port_is_told_to_wait_and_sends_nothing(site):
    with owed.lock(REF):
        r = post("/toggle", {"port": "9"})
    assert r.status_code == 429 and r["Retry-After"] == str(owed.LOCK_SECONDS)
    assert site.sent == []
    assert [k for k in caches["poe-rate-limit"]._cache if "toggle" in k] == []  # the claim was given back


# --- a person's /power always wins ---------------------------------------------------------------------------------

def test_a_deliberate_off_is_never_undone(site, monkeypatch):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    caches["poe-rate-limit"].delete("snmp_switch:toggle:legacy:9")  # the cycle's hold is over
    r = post("/power", {"port": 9, "on": False})
    assert r.status_code == 200 and r.json()["state"] == "off"
    assert owed.owed(REF) is None
    site.sent.clear()
    assert finish(site, now=time.time() + 60) == []
    assert site.sent == [] and site.state["9"] == "off"


def test_a_deliberate_on_removes_the_record_too(site, monkeypatch):
    die_after_off(monkeypatch)
    with pytest.raises(Killed):
        post("/toggle", {"port": "9"})
    caches["poe-rate-limit"].delete("snmp_switch:toggle:legacy:9")
    assert post("/power", {"port": 9, "on": True}).json()["state"] == "on"
    assert owed.owed(REF) is None


def test_power_waits_while_the_poller_switches_the_port(site):
    with owed.lock(REF):
        r = post("/power", {"port": 9, "on": False})
    assert r.status_code == 429 and r["Retry-After"] == str(owed.LOCK_SECONDS)
    assert site.sent == []
    assert [k for k in caches["poe-rate-limit"]._cache if "toggle" in k] == []


# --- the switch poller runs the finisher after each poll, and a failure there does not stop the polling ----------

class FakePoller:
    def __init__(self):
        self.polls = 0
        self.totals = {}

    def poll_once(self):
        self.polls += 1


def test_the_poller_loop_calls_the_finisher_after_each_poll(monkeypatch):
    monkeypatch.setattr(switch_poller, "notify", lambda state: None)
    calls = []
    switch_poller.run(FakePoller(), 2.0, polls=3, sleep=lambda s: None, clock=lambda: 0.0,
                      finish=lambda: calls.append(1))
    assert calls == [1, 1, 1]


def test_a_finisher_that_fails_is_logged_and_the_polling_goes_on(monkeypatch, caplog):
    monkeypatch.setattr(switch_poller.owed, "finish", lambda *a: (_ for _ in ()).throw(ConnectionError("redis")))
    spec = types.SimpleNamespace(index=2, access_ports=2, gateway_trunk_port=51, downstream_trunk_ports=(),
                                 house_uplink_port=52)
    finish_once = switch_poller.finisher([spec])
    with caplog.at_level(logging.ERROR):
        finish_once()  # does not raise
    assert "could not be checked" in caplog.text


def test_the_finisher_covers_every_board_port_of_every_switch(monkeypatch):
    seen = []
    monkeypatch.setattr(switch_poller.owed, "finish", lambda refs, open_port, tell: seen.extend(refs))
    spec = types.SimpleNamespace(index=2, access_ports=3, gateway_trunk_port=51, downstream_trunk_ports=(2,),
                                 house_uplink_port=52)
    switch_poller.finisher([spec])()
    assert seen == [PortRef(2, 1), PortRef(2, 3)]
