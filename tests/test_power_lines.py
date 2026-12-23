"""What a board page can state of a power cycle (fpgas.online-site issues 303 to 305): every on line says who switched
the port on, the messages carry what happened to the power as data ("power"), and the end of a cycle is kept for
owed.KEEP_FINISHED once the switch confirmed its on, and only then."""

import logging
import time

import pytest
from django.core.cache import caches
from django.test import override_settings

from snmp_switch import owed, switches, views
from snmp_switch.switches import PoeConfigError
from tests.test_owed_on import OTHER, REF, finish, post, site  # noqa: F401  (site: the fixture)

REAL_SLEEP = time.sleep  # the fixture replaces time.sleep for the views


@pytest.fixture()
def later(site, monkeypatch):  # noqa: F811
    """The setting on, the ons left for later kept in `site.later`, sleeps recorded in `site.slept`."""
    site.later, site.slept = [], []
    monkeypatch.setattr(views, "_later", site.later.append)
    monkeypatch.setattr(views.time, "sleep", site.slept.append)
    with override_settings(SNMP_SWITCH_OWED_ON_FINISHER=True):
        yield site


def powers(switch):
    return [p for _, p in switch.powers]


# --- a Reset where the poller finishes owed ons: the on in its thread ----------------------------------------------

def test_a_resets_on_in_its_thread_is_kept_with_its_off_and_who(later):
    before = time.time()
    post("/toggle", {"port": "9"})
    off = powers(later)[0]
    assert off["event"] == "off" and off["due"] == pytest.approx(off["at"] + 10, abs=1e-6)
    assert owed.last_cycle(REF) is None  # nothing is kept before the on
    later.later[0]()
    on = powers(later)[1]
    assert on == {"event": "on", "at": on["at"], "by": "reset"}
    kept = owed.last_cycle(REF)
    assert kept == {"off_at": off["at"], "on_at": on["at"], "by": "reset", "why": "reset", "id": kept["id"]}
    assert before <= kept["off_at"] <= kept["on_at"] <= time.time()


def test_a_resets_on_the_switch_did_not_confirm_keeps_nothing(later):
    post("/toggle", {"port": "9"})
    later.fail_on = TimeoutError("no answer")
    later.later[0]()
    assert owed.last_cycle(REF) is None and owed.owed(REF) is not None  # left to the poller
    assert powers(later)[-1]["event"] == "on-failed"
    assert later.told[-1][1].startswith("snmp: the switch did not confirm switching the power back on at ")
    assert later.told[-1][1].endswith("; the switch poller tries again")


def test_the_site_cycle_is_kept_as_the_sites_with_its_why(later):
    assert views.cycle_port(None, 9, "the FPGA did not restart") == ["off", "on"]
    kept = owed.last_cycle(REF)
    assert (kept["by"], kept["why"]) == ("cycle", "the FPGA did not restart")
    assert kept["off_at"] is not None and kept["off_at"] <= kept["on_at"]
    assert powers(later)[-1] == {"event": "on", "at": kept["on_at"], "by": "cycle"}
    assert later.told[-1][1].endswith(", by the site's power cycle (the FPGA did not restart)")


# --- a Reset in its request: a host without the setting --------------------------------------------------------------

def test_a_reset_in_its_request_is_kept_and_its_on_line_is_not_bare(site):  # noqa: F811
    post("/toggle", {"port": "9"})
    assert [line for _, line in site.told] == ["snmp: set power off", "snmp: set power on, by the Reset"]
    off, on = powers(site)
    assert off == {"event": "off", "at": off["at"]}  # no due: the on is sent in the request
    kept = owed.last_cycle(REF)
    assert kept == {"off_at": off["at"], "on_at": on["at"], "by": "reset", "why": "reset", "id": kept["id"]}


def test_an_on_that_failed_in_the_request_keeps_nothing(site):  # noqa: F811
    site.fail_on = TimeoutError("no answer")
    assert post("/toggle", {"port": "9"}).status_code == 502
    assert owed.last_cycle(REF) is None
    assert site.told[-1][1] == "snmp: the switch did not confirm switching the power back on"
    assert powers(site)[-1]["event"] == "on-failed"


def test_a_cut_the_switch_refused_is_no_cycle_to_keep(site, monkeypatch):  # noqa: F811
    real = switches.LegacyPort.set
    monkeypatch.setattr(switches.LegacyPort, "set", lambda self, on: "on" if not on else real(self, on))
    assert post("/toggle", {"port": "9"}).status_code == 502  # the switch did not switch it off
    assert owed.last_cycle(REF) is None


def test_the_record_notes_the_off_the_switch_confirmed_before_the_wait(site, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(views.time, "sleep", lambda s: seen.append(owed.owed(REF)))
    post("/toggle", {"port": "9"})
    off_at = powers(site)[0]["at"]
    assert seen[0]["off_at"] == off_at  # a process that dies in the wait leaves its off time to the poller
    assert seen[0]["due"] == pytest.approx(off_at + views.OFF_SECONDS, abs=1e-6)


# --- the switch poller --------------------------------------------------------------------------------------------

def test_the_pollers_on_is_kept_with_the_off_its_record_noted(site):  # noqa: F811
    rec = owed.record(REF, 0.5, "reset")
    rec = owed.reschedule(REF, rec, 1000.5, 1000.0)
    site.state["9"] = "off"
    assert finish(site, now=1000.5 + owed.FINISH_AFTER) == [(REF, "on")]
    kept = owed.last_cycle(REF)
    assert kept == {"off_at": 1000.0, "on_at": kept["on_at"], "by": "poller", "why": "reset", "id": rec["id"]}
    assert powers(site) == [{"event": "on", "at": kept["on_at"], "by": "poller"}]


def test_a_cycle_that_died_before_its_off_was_answered_is_kept_without_an_off_time(site):  # noqa: F811
    owed.record(REF, -owed.FINISH_AFTER - 1, "reset")
    site.state["9"] = "off"
    finish(site)
    assert owed.last_cycle(REF)["off_at"] is None  # a page then says nothing of when the power was cut


def test_a_port_found_on_or_a_poller_on_that_failed_keeps_nothing(site):  # noqa: F811
    owed.record(REF, -owed.FINISH_AFTER - 1, "reset")
    assert finish(site) == [(REF, "was-on")]  # the port was on: the poller switched nothing on
    assert owed.last_cycle(REF) is None
    owed.record(REF, -owed.FINISH_AFTER - 1, "reset")
    site.state["9"], site.fail_on = "off", TimeoutError("no answer")
    assert finish(site) == []
    assert owed.last_cycle(REF) is None


# --- what removes a kept cycle -------------------------------------------------------------------------------------

def keep_one():
    owed.finished(REF, {"by": "reset", "id": "abc", "off_at": 1.0}, 2.0, owed.BY_RESET)
    assert owed.last_cycle(REF) is not None


def test_a_new_cycles_record_removes_the_kept_one(site):  # noqa: F811
    keep_one()
    owed.record(REF, 10, "reset")
    assert owed.last_cycle(REF) is None


@pytest.mark.parametrize("on", [True, False])
def test_a_power_request_removes_the_kept_one(site, on):  # noqa: F811
    keep_one()
    assert post("/power", {"port": "9", "on": on}).status_code == 200
    assert owed.last_cycle(REF) is None


def test_a_power_request_that_was_refused_leaves_it(site):  # noqa: F811
    assert post("/power", {"port": "9", "on": True}).status_code == 200
    keep_one()
    assert post("/power", {"port": "9", "on": False}).status_code == 429  # held after the on: nothing decided
    assert owed.last_cycle(REF) is not None


def test_a_kept_cycle_is_of_its_port_only(site):  # noqa: F811
    keep_one()
    assert owed.last_cycle(OTHER) is None
    owed.record(OTHER, 10, "reset")
    assert owed.last_cycle(REF) is not None


def test_a_kept_cycle_runs_out(site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owed, "KEEP_FINISHED", 1)
    keep_one()
    REAL_SLEEP(1.2)
    assert owed.last_cycle(REF) is None


def test_it_is_kept_for_fifteen_minutes(site, monkeypatch):  # noqa: F811
    set_ = []
    store = caches["poe-rate-limit"]
    real = store.set
    monkeypatch.setattr(store, "set", lambda key, value, timeout=None: set_.append((key, timeout)) or real(key, value, timeout))
    keep_one()
    assert set_ == [(owed.finished_key(REF), 15 * 60)]


# --- a store that does not answer ----------------------------------------------------------------------------------

class Broken:
    def get(self, key):
        raise ConnectionError("redis gone")

    def set(self, *args, **kwargs):
        raise ConnectionError("redis gone")

    def delete(self, key):
        raise ConnectionError("redis gone")


def test_reading_a_kept_cycle_or_an_owed_on_from_a_store_that_does_not_answer_is_refused(site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(owed, "_store", lambda: Broken())
    with pytest.raises(PoeConfigError, match="not answering"):
        owed.last_cycle(REF)
    with pytest.raises(PoeConfigError, match="not answering"):
        owed.owed(REF)


def test_a_kept_cycle_that_cannot_be_written_or_removed_is_logged_and_nothing_else(site, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(owed, "_store", lambda: Broken())
    with caplog.at_level(logging.ERROR, "snmp_switch.owed"):
        owed.finished(REF, {"by": "reset", "id": "abc"}, 2.0, owed.BY_RESET)
        owed.forget_finished(REF)
    assert "could not be kept" in caplog.text and "could not be removed" in caplog.text


def test_an_off_the_switch_did_not_answer_with_an_on_it_confirmed_is_kept_without_an_off_time(site, monkeypatch):  # noqa: F811
    real = switches.LegacyPort.set

    def no_answer_to_the_off(self, on):
        if not on:
            real(self, on)
            raise TimeoutError("no answer")  # the cut may have happened
        return real(self, on)
    monkeypatch.setattr(switches.LegacyPort, "set", no_answer_to_the_off)
    assert post("/toggle", {"port": "9"}).status_code == 502  # the board may or may not have restarted
    kept = owed.last_cycle(REF)
    assert (kept["off_at"], kept["by"]) == (None, "reset")


def test_a_new_cycle_is_refused_when_the_earlier_ones_end_cannot_be_removed(site, monkeypatch):  # noqa: F811
    keep_one()
    store = caches["poe-rate-limit"]
    real = store.delete

    def broken(key, *args, **kwargs):
        if key == owed.finished_key(REF):
            raise ConnectionError("redis gone")
        return real(key, *args, **kwargs)
    monkeypatch.setattr(store, "delete", broken)
    with pytest.raises(PoeConfigError, match="not answering"):
        owed.record(REF, 10, "reset")
    assert owed.owed(REF) is None  # no owed on beside the earlier cycle's end


@pytest.mark.parametrize("alias, words", [(None, "SNMP_SWITCH_RATE_LIMIT_CACHE is not set"),
                                          ("no-such-cache", "not answering")])
def test_a_store_that_is_not_configured_is_refused_by_the_readers(site, alias, words):  # noqa: F811
    with override_settings(SNMP_SWITCH_RATE_LIMIT_CACHE=alias):
        for read in (owed.owed, owed.last_cycle):
            with pytest.raises(PoeConfigError, match=words):
                read(REF)
