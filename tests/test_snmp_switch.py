"""The /snmp/status and /snmp/toggle endpoints against the library's
in-process VirtualSwitch, configured the way the per-port-VLAN hosts are:
a switches file (the one infra renders to /etc/fpgas/switches.yml) plus a
per-switch SNMP write community in the environment.

Requires the net-snmp CLI tools (apt: snmp), like the switch_setup tests.
"""

import asyncio
import json
import logging
import os
import textwrap
import time
import types
from datetime import datetime

import pytest
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.cache import caches
from django.test import Client, override_settings
from netgear_switch.errors import NetgearSwitchError
from netgear_switch.virtual.server import VirtualSwitch
from pysnmp.hlapi import v3arch

from snmp_switch import owed, switches, utils, views
from snmp_switch.switches import PortRef
from switch_setup.plan import SwitchSpec
from tests import policy

PORT = 3  # PoE admin-enabled in the virtual S3300's seed
OTHER_PORT = 4  # an access port like PORT, but not one the site offers
# what write_switches() below says of every switch: not access ports at all
TRUNK_PORT = 51
UPLINK_PORT = 52


def confirmed(response):
    """A power or link answer's body without its `at`, after checking `at` is an ISO 8601 time with its offset taken
    while the request ran (the page compares it with the dashboard reading's start)."""
    body = response.json()
    at = datetime.fromisoformat(body.pop("at"))
    assert at.tzinfo is not None and abs((datetime.now().astimezone() - at).total_seconds()) < 60, at
    return body


def claims():
    """The ports' holds in the store (claims), leaving out the records of owed ons (snmp_switch.owed)."""
    return [k for k in caches["poe-rate-limit"]._cache if ":owed-on" not in k]


def post(path, body):
    return Client().post(path, data=json.dumps(body), content_type="application/json")


@pytest.fixture(autouse=True)
def no_switch_env(monkeypatch):
    """Start every test unconfigured: no legacy SNMP_SWITCH_* and no FPGAS_SWITCH*."""
    for k in list(os.environ):
        if k.startswith(("SNMP_SWITCH_", "FPGAS_SWITCH")):
            monkeypatch.delenv(k)


@pytest.fixture(autouse=True)
def site_offers_port(no_switch_env):
    """The site's policy offers PORT on switch 2 and nothing else, and no
    port has been power-cycled yet."""
    policy.OFFERED.clear()
    policy.OFFERED.add((2, PORT))
    policy.ASKED.clear()
    caches["poe-rate-limit"].clear()


@pytest.fixture()
def no_switch_traffic(monkeypatch):
    """Fail the test if anything is opened towards a switch, either scheme."""
    def refuse(*args, **kwargs):
        raise AssertionError("a refused request reached the switch client")
    monkeypatch.setattr(switches, "SyncSwitch", refuse)
    monkeypatch.setattr(switches, "snmp_get_state", refuse)
    monkeypatch.setattr(switches, "snmp_set_state", refuse)


@pytest.fixture()
def virtual_switch():
    vs = VirtualSwitch("gsm7228ps")  # the S3300, welland switch 2
    vs.start()
    yield vs
    vs.stop()


def write_switches(tmp_path, *switches):
    entries = "".join(textwrap.dedent(f"""
          - index: {index}
            model: {model}
            mgmt_host: {mgmt_host}
            access_ports: 48
            gateway_trunk_port: 51
            downstream_trunk_ports: []
            house_uplink_port: 52
        """) for index, model, mgmt_host in switches)
    cfg = tmp_path / "switches.yml"
    cfg.write_text("switches:" + entries)
    return cfg


@pytest.fixture()
def switch_2(virtual_switch, tmp_path, monkeypatch):
    cfg = write_switches(tmp_path, (2, "s3300", f"{virtual_switch.host}:{virtual_switch.port}"))
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(cfg))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_2", virtual_switch.community)
    return virtual_switch


@pytest.fixture()
def switch_2_untouchable(tmp_path, monkeypatch, no_switch_traffic):
    """Switch 2 configured as in switch_2, with no switch behind it: the
    request must be answered without one."""
    cfg = write_switches(tmp_path, (2, "s3300", "192.0.2.1:161"))
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(cfg))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_2", "not-used")


@pytest.fixture()
def legacy_switch(monkeypatch):
    """The legacy flat scheme (one SNMPv3 switch, no index), with the SNMP
    calls recorded instead of sent. The site offers its port 9."""
    calls = []

    async def get_state(**params):
        calls.append(("get", params["port"]))
        return {"state": "on"}

    async def set_state(state, **params):
        calls.append(("set", params["port"], state))
        return {"state": {"1": "on", "2": "off"}[state]}

    monkeypatch.setenv("SNMP_SWITCH_HOST", "192.0.2.2")
    monkeypatch.setattr(switches, "mk_params", dict)
    monkeypatch.setattr(switches, "snmp_get_state", get_state)
    monkeypatch.setattr(switches, "snmp_set_state", set_state)
    # the view's pause between off and on, without stopping the tests' clock
    monkeypatch.setattr("snmp_switch.views.time", types.SimpleNamespace(sleep=lambda seconds: None))
    policy.OFFERED.clear()
    policy.OFFERED.add((None, 9))
    return calls


def test_status_unconfigured_is_a_503_with_a_reason():
    r = post("/status", {"port": "42"})
    assert r.status_code == 503
    assert "not configured" in r.json()["error"]


def test_status_reports_the_port_poe_state(switch_2):
    r = post("/status", {"port": str(PORT), "switch": 2})
    assert r.status_code == 200
    assert r.json() == {"state": "on"}


def test_toggle_power_cycles_the_port(switch_2):
    r = post("/toggle", {"port": str(PORT), "switch": 2})
    assert r.status_code == 200
    assert r.json() == {str(PORT): ["off", "on"]}
    assert switch_2.state.poe[PORT].admin is True


def test_the_only_configured_switch_is_implied(switch_2):
    r = post("/status", {"port": str(PORT)})
    assert r.status_code == 200
    assert r.json() == {"state": "on"}


def test_switch_is_required_when_several_are_configured(virtual_switch, tmp_path, monkeypatch):
    host = f"{virtual_switch.host}:{virtual_switch.port}"
    cfg = write_switches(tmp_path, (1, "gsm7252ps", host), (2, "s3300", host))
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(cfg))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY", virtual_switch.community)
    r = post("/status", {"port": str(PORT)})
    assert r.status_code == 400
    assert "switch" in r.json()["error"]


def test_unknown_switch_is_a_400(switch_2):
    r = post("/status", {"port": str(PORT), "switch": 7})
    assert r.status_code == 400
    assert "switch 7" in r.json()["error"]


# --- only a port the site offers as a board ------------------------------


@pytest.mark.parametrize("path", ["/status", "/toggle"])
@pytest.mark.parametrize("port", [OTHER_PORT, 1, 48])
def test_a_port_the_site_does_not_offer_is_refused_and_the_switch_never_asked(switch_2_untouchable, path, port):
    r = post(path, {"port": str(port), "switch": 2})
    assert r.status_code == 403
    assert r.json() == {"error": f"switch 2 port {port} is not a board this site offers; "
                                 "nothing was sent to the switch"}
    assert policy.ASKED == [(2, port)]


# --- never a trunk, an uplink or a port outside the access ports ----------
#
# The site's policy answers from what boards registered, and a registration
# can be wrong or forged. Whatever the policy would say, a port the switches
# file does not make an access port is refused before the policy is asked.

# A head switch as a site describes one: 40 access ports, with the ports above
# them given other jobs, and (to show the range alone is not the test) a
# downstream trunk that lies inside the access range.
HEAD = SwitchSpec(index=1, model="gsm7252ps", mgmt_host="192.0.2.1", access_ports=40,
                  gateway_trunk_port=47, downstream_trunk_ports=(50, 12), house_uplink_port=48)


@pytest.mark.parametrize("port, board", [
    (1, True), (11, True), (13, True), (40, True),
    (12, False),  # a downstream trunk inside the access range
    (0, False), (-1, False), (41, False), (46, False),  # outside the access ports
    (47, False), (48, False), (50, False),  # gateway trunk, uplink, downstream trunk
    (52, False), (60, False), (999, False),
])
def test_only_an_access_port_with_no_other_job_can_be_a_boards(port, board):
    assert switches.is_access_port(HEAD, port) is board


@pytest.fixture()
def head_switch_untouchable(tmp_path, monkeypatch, no_switch_traffic):
    """HEAD configured as switch 1, with no switch behind it, and a site
    policy that says yes to every port (as after forged registrations)."""
    cfg = tmp_path / "switches.yml"
    cfg.write_text(textwrap.dedent("""
        switches:
          - index: 1
            model: gsm7252ps
            mgmt_host: 192.0.2.1
            access_ports: 40
            gateway_trunk_port: 47
            downstream_trunk_ports: [50, 12]
            house_uplink_port: 48
        """))
    monkeypatch.setenv("FPGAS_SWITCHES_CONFIG", str(cfg))
    monkeypatch.setenv("FPGAS_SWITCH_COMMUNITY_1", "not-used")
    monkeypatch.setattr(policy, "OFFERED", type("Everything", (), {"__contains__": lambda self, item: True})())


@pytest.mark.parametrize("path", ["/status", "/toggle"])
@pytest.mark.parametrize("port", [12, 41, 46, 47, 48, 50, 52, 60, 999])
def test_a_trunk_uplink_or_out_of_range_port_is_refused_even_if_the_site_would_offer_it(
        head_switch_untouchable, path, port):
    r = post(path, {"port": port, "switch": 1})
    assert r.status_code == 403
    assert r.json() == {"error": f"switch 1 port {port} is not a board this site offers; "
                                 "nothing was sent to the switch"}
    assert policy.ASKED == []  # refused on the switch's own description, before the site is asked
    # and it took no one's turn at the rate limit
    assert caches["poe-rate-limit"]._cache == {}


@pytest.mark.parametrize("port", [TRUNK_PORT, UPLINK_PORT])
def test_the_trunk_and_uplink_of_the_downstream_switch_are_refused_too(switch_2_untouchable, port):
    policy.OFFERED.add((2, port))
    assert post("/toggle", {"port": port, "switch": 2}).status_code == 403
    assert policy.ASKED == []


def test_the_policy_is_asked_about_the_switch_the_request_implies(switch_2):
    """One switch configured and none named: the policy still hears which."""
    assert post("/status", {"port": str(PORT)}).status_code == 200
    assert policy.ASKED == [(2, PORT)]


@pytest.mark.parametrize("path", ["/status", "/toggle"])
@pytest.mark.parametrize("unset", [None, ""])
def test_a_site_with_no_port_policy_refuses_everything(switch_2_untouchable, path, unset):
    """Fail closed: this package on a project that has not said which ports
    are boards must not be an open endpoint."""
    with override_settings(SNMP_SWITCH_PORT_POLICY=unset):
        r = post(path, {"port": str(PORT), "switch": 2})
    assert r.status_code == 503
    assert "SNMP_SWITCH_PORT_POLICY is not set" in r.json()["error"]


def test_a_port_policy_that_cannot_be_imported_refuses_everything(switch_2_untouchable):
    with override_settings(SNMP_SWITCH_PORT_POLICY="tests.policy.no_such_function"):
        r = post("/toggle", {"port": str(PORT), "switch": 2})
    assert r.status_code == 503
    assert "SNMP_SWITCH_PORT_POLICY" in r.json()["error"]


# --- the legacy flat scheme: one switch, no index -------------------------


def test_legacy_scheme_toggles_a_port_the_site_offers(legacy_switch):
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 200
    assert r.json() == {"9": ["off", "on"]}
    assert legacy_switch == [("set", "9", "2"), ("set", "9", "1")]
    assert policy.ASKED == [(None, 9)]


def test_legacy_scheme_reports_a_port_the_site_offers(legacy_switch):
    r = post("/status", {"port": "9"})
    assert (r.status_code, r.json()) == (200, {"state": "on"})
    assert legacy_switch == [("get", "9")]


@pytest.mark.parametrize("path", ["/status", "/toggle"])
def test_legacy_scheme_refuses_a_port_the_site_does_not_offer(legacy_switch, path):
    r = post(path, {"port": "10"})
    assert r.status_code == 403
    assert "port 10 is not a board this site offers" in r.json()["error"]
    assert legacy_switch == []


def test_legacy_scheme_has_no_switch_to_name(legacy_switch):
    r = post("/toggle", {"port": "9", "switch": 1})
    assert r.status_code == 400
    assert "'switch' is not accepted" in r.json()["error"]
    assert legacy_switch == []


# --- a port is held after each switch: one request at a time ---------------


def test_a_second_toggle_inside_the_interval_is_a_429_and_the_switch_is_left_alone(switch_2, monkeypatch):
    sets = []
    real_set = switches.LibraryPort.set
    monkeypatch.setattr(switches.LibraryPort, "set", lambda self, on: sets.append(on) or real_set(self, on))
    assert post("/toggle", {"port": str(PORT), "switch": 2}).status_code == 200
    assert sets == [False, True]
    r = post("/toggle", {"port": str(PORT), "switch": 2})
    assert r.status_code == 429
    assert 1 <= int(r["Retry-After"]) <= 60
    assert (f"switch 2 port {PORT} was switched a moment ago; try again in {r['Retry-After']} seconds"
            in r.json()["error"])
    assert sets == [False, True]
    assert switch_2.state.poe[PORT].admin is True


def test_retry_after_is_never_longer_than_the_hold(legacy_switch):
    """Whatever the store holds (a hold since shortened, a clock that
    moved), nobody is told to wait longer than the longest hold."""
    caches["poe-rate-limit"].add("snmp_switch:toggle:legacy:9", time.time() + 86400, timeout=60)
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 429
    assert r["Retry-After"] == "60"
    assert legacy_switch == []


# --- a port this view switched off is not left off ------------------------


@pytest.fixture()
def flaky_on(legacy_switch, monkeypatch):
    """The legacy switch, whose next `failures["on"]` answers to "on" (and
    `failures["off"]` to "off") go missing after the switch acted on them."""
    failures = {"on": 0, "off": 0}
    real = switches.snmp_set_state

    async def set_state(state, **params):
        answer = await real(state, **params)
        step = {"1": "on", "2": "off"}[state]
        if failures[step]:
            failures[step] -= 1
            raise TimeoutError("no answer from the switch")
        return answer

    monkeypatch.setattr(switches, "snmp_set_state", set_state)
    return failures


def test_on_is_tried_again_when_its_first_answer_goes_missing(flaky_on, legacy_switch):
    flaky_on["on"] = 1
    r = post("/toggle", {"port": "9"})
    assert (r.status_code, r.json()) == (200, {"9": ["off", "on"]})
    assert legacy_switch == [("set", "9", "2"), ("set", "9", "1"), ("set", "9", "1")]
    # it was a power cycle: the limit holds
    assert post("/toggle", {"port": "9"}).status_code == 429


def test_a_port_that_may_be_left_off_can_be_reset_again_at_once(flaky_on, legacy_switch):
    flaky_on["on"] = 3  # every try
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 502
    assert "The port may be off: press Reset again" in r.json()["error"]
    assert legacy_switch == [("set", "9", "2")] + [("set", "9", "1")] * 3
    # the claim was given back: the next Reset is not told to wait, and works
    legacy_switch.clear()
    r = post("/toggle", {"port": "9"})
    assert (r.status_code, r.json()) == (200, {"9": ["off", "on"]})
    assert legacy_switch == [("set", "9", "2"), ("set", "9", "1")]


def test_a_port_the_switch_still_reports_off_counts_as_left_off(legacy_switch, monkeypatch):
    async def stays_off(state, **params):
        legacy_switch.append(("set", params["port"], state))
        return {"state": "off"}

    monkeypatch.setattr(switches, "snmp_set_state", stays_off)
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 502
    assert "The port may be off" in r.json()["error"]
    assert claims() == [] and owed.owed(PortRef(None, 9)) is not None  # the port may be off: its on stays owed


def test_when_off_fails_on_is_still_sent_and_reset_can_be_pressed_again(flaky_on, legacy_switch):
    """The answer to "off" went missing: whether the port went off is not
    known, so "on" is sent all the same, and no power cycle is counted."""
    flaky_on["off"] = 1
    r = post("/toggle", {"port": "9"})
    assert r.status_code == 502
    assert "may or may not have restarted" in r.json()["error"] and "the port is on" in r.json()["error"]
    assert legacy_switch == [("set", "9", "2"), ("set", "9", "1")]
    assert post("/toggle", {"port": "9"}).status_code == 200


def test_the_per_port_vlan_switch_is_switched_back_on_too(switch_2, monkeypatch):
    """The same, through netgear_switch: the first "on" never reaches the
    virtual switch; the second gets through."""
    real_set_poe = switches.SyncSwitch.set_poe
    failed = []

    def set_poe(self, port, on):
        if on and not failed:
            failed.append(port)
            raise NetgearSwitchError("timeout")
        return real_set_poe(self, port, on)

    monkeypatch.setattr(switches.SyncSwitch, "set_poe", set_poe)
    monkeypatch.setattr("snmp_switch.views.time", types.SimpleNamespace(sleep=lambda seconds: None))
    r = post("/toggle", {"port": str(PORT), "switch": 2})
    assert (r.status_code, r.json()) == (200, {str(PORT): ["off", "on"]})
    assert failed == [PORT]
    assert switch_2.state.poe[PORT].admin is True


def test_the_interval_is_per_port(legacy_switch):
    policy.OFFERED.add((None, 8))
    assert post("/toggle", {"port": "9"}).status_code == 200
    assert post("/toggle", {"port": "8"}).status_code == 200
    assert post("/toggle", {"port": "9"}).status_code == 429


def test_a_port_can_be_cycled_again_after_the_hold(legacy_switch):
    with override_settings(SNMP_SWITCH_OFF_AFTER_ON=1):
        assert post("/toggle", {"port": "9"}).status_code == 200
        assert post("/toggle", {"port": "9"}).status_code == 429
        time.sleep(1.1)
        assert post("/toggle", {"port": "9"}).status_code == 200


# --- Tim, 17 Oct 2026: off -> on ~10 s, on -> off ~60 s, no other limit -----------------------


def test_the_defaults_are_tims_ten_seconds_after_off_and_sixty_after_on(legacy_switch):
    r = power({"port": 9, "on": False})
    assert confirmed(r) == {"state": "off", "next_in": 10}
    r = power({"port": 9, "on": True})
    assert r.status_code == 429 and 1 <= int(r["Retry-After"]) <= 10
    caches["poe-rate-limit"].clear()
    r = power({"port": 9, "on": True})
    assert confirmed(r) == {"state": "on", "next_in": 60}
    r = power({"port": 9, "on": False})
    assert r.status_code == 429 and 10 < int(r["Retry-After"]) <= 60


def test_after_off_the_port_can_be_switched_on_once_the_short_hold_is_over(legacy_switch):
    with override_settings(SNMP_SWITCH_ON_AFTER_OFF=1, SNMP_SWITCH_OFF_AFTER_ON=3600):
        assert confirmed(power({"port": 9, "on": False})) == {"state": "off", "next_in": 1}
        assert power({"port": 9, "on": True}).status_code == 429
        time.sleep(1.1)
        assert confirmed(power({"port": 9, "on": True})) == {"state": "on", "next_in": 3600}
        r = power({"port": 9, "on": False})
        assert r.status_code == 429 and int(r["Retry-After"]) > 3500
    assert legacy_switch == [("set", "9", "2"), ("set", "9", "1")]


def test_a_reset_holds_the_port_as_a_switch_on_does(legacy_switch):
    with override_settings(SNMP_SWITCH_ON_AFTER_OFF=1, SNMP_SWITCH_OFF_AFTER_ON=3600):
        assert post("/toggle", {"port": "9"}).status_code == 200
        time.sleep(1.1)
        r = power({"port": 9, "on": False})
    assert r.status_code == 429 and int(r["Retry-After"]) > 3500


def test_retry_after_is_never_longer_than_the_longest_hold(legacy_switch):
    caches["poe-rate-limit"].add("snmp_switch:toggle:legacy:9", time.time() + 86400, timeout=60)
    with override_settings(SNMP_SWITCH_ON_AFTER_OFF=5, SNMP_SWITCH_OFF_AFTER_ON=7):
        r = power({"port": 9, "on": True})
    assert r.status_code == 429 and r["Retry-After"] == "7"


def test_the_retired_single_interval_is_refused_by_name(legacy_switch):
    with override_settings(SNMP_SWITCH_TOGGLE_INTERVAL=60):
        r = power({"port": 9, "on": False})
    assert r.status_code == 503
    assert "SNMP_SWITCH_TOGGLE_INTERVAL is no longer read" in r.json()["error"]
    assert legacy_switch == []


def test_status_is_not_rate_limited(legacy_switch):
    assert post("/toggle", {"port": "9"}).status_code == 200
    assert post("/status", {"port": "9"}).status_code == 200
    assert post("/status", {"port": "9"}).status_code == 200


def test_a_refused_port_takes_no_ones_turn(legacy_switch):
    """The policy comes first: asking for a port that is not offered neither
    reaches the limit store nor delays the offered port."""
    assert post("/toggle", {"port": "10"}).status_code == 403
    assert post("/toggle", {"port": "10"}).status_code == 403
    assert post("/toggle", {"port": "9"}).status_code == 200


@pytest.mark.parametrize("broken, reason", [
    ({"SNMP_SWITCH_RATE_LIMIT_CACHE": None}, "SNMP_SWITCH_RATE_LIMIT_CACHE is not set"),
    ({"SNMP_SWITCH_RATE_LIMIT_CACHE": "no-such-cache"}, "the store of the ports' holds is not answering"),
    ({"SNMP_SWITCH_ON_AFTER_OFF": 0}, "SNMP_SWITCH_ON_AFTER_OFF must be"),
    ({"SNMP_SWITCH_ON_AFTER_OFF": None}, "SNMP_SWITCH_ON_AFTER_OFF must be"),
    ({"SNMP_SWITCH_OFF_AFTER_ON": True}, "SNMP_SWITCH_OFF_AFTER_ON must be"),
    ({"SNMP_SWITCH_OFF_AFTER_ON": 1.5}, "SNMP_SWITCH_OFF_AFTER_ON must be"),
])
def test_toggle_without_a_working_rate_limit_is_refused(legacy_switch, broken, reason):
    """Fail closed: no limit store, or one that cannot be asked, is not
    permission to power-cycle without a limit."""
    with override_settings(**broken):
        r = post("/toggle", {"port": "9"})
    assert r.status_code == 503
    assert reason in r.json()["error"]
    assert legacy_switch == []


# --- the legacy bulk routes are gone --------------------------------------


@pytest.mark.parametrize("path", ["/toggle_all", "/off_all"])
def test_the_bulk_routes_are_gone(legacy_switch, path):
    assert post(path, {}).status_code == 404
    assert Client().get(path).status_code == 404
    assert legacy_switch == []


# --- malformed requests ---------------------------------------------------

HUGE = "9" * 5000  # longer than int() will convert


@pytest.mark.parametrize("path", ["/status", "/toggle"])
@pytest.mark.parametrize("body", [
    {}, {"switch": 2},  # no port
    {"port": None, "switch": 2}, {"port": "", "switch": 2}, {"port": "three", "switch": 2},
    {"port": -3, "switch": 2}, {"port": "-3", "switch": 2}, {"port": 0, "switch": 2},
    {"port": 1000, "switch": 2}, {"port": 10 ** 30, "switch": 2}, {"port": HUGE, "switch": 2},
    {"port": 3.0, "switch": 2}, {"port": True, "switch": 2}, {"port": [3], "switch": 2},
    # one spelling per port: nothing that only looks like a board's port
    {"port": "03", "switch": 2}, {"port": " 3", "switch": 2}, {"port": "3\n", "switch": 2},
    {"port": "\uff13", "switch": 2},
    # the switch
    {"port": "3", "switch": 7}, {"port": "3", "switch": "two"}, {"port": "3", "switch": -2},
    {"port": "3", "switch": HUGE}, {"port": "3", "switch": 2.0}, {"port": "3", "switch": [2]},
    # not an object at all
    [3], "3", 3, None,
])
def test_a_malformed_request_is_a_clean_400(switch_2_untouchable, path, body):
    r = post(path, body)
    assert r.status_code == 400
    assert r.json()["error"]


@pytest.mark.parametrize("path", ["/status", "/toggle", "/power"])
def test_a_body_that_is_not_json_is_a_clean_400(switch_2_untouchable, path):
    r = Client().post(path, data="port=3&switch=2", content_type="application/json")
    assert r.status_code == 400
    assert "expected a JSON body" in r.json()["error"]


# --- cross-site requests: refused before anything is read (the coordinator, 2026-10-09) ---

BODY = json.dumps({"switch": 2, "port": 3, "on": False})


@pytest.mark.parametrize("path", ["/status", "/toggle", "/power"])
@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data"])
def test_a_cross_site_form_or_text_post_is_refused(switch_2_untouchable, path, content_type):
    """What a page on another site can send without a preflight: no JSON content type."""
    r = Client().generic("POST", path, BODY, content_type=content_type, HTTP_SEC_FETCH_SITE="cross-site")
    assert r.status_code == 403 and "nothing was sent to the switch" in r.json()["error"]


@pytest.mark.parametrize("path", ["/status", "/toggle", "/power"])
@pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
def test_a_json_post_from_anywhere_but_our_own_pages_is_refused(switch_2_untouchable, path, site):
    r = Client().post(path, BODY, content_type="application/json", HTTP_SEC_FETCH_SITE=site)
    assert r.status_code == 403 and site in r.json()["error"]


@pytest.mark.parametrize("site", [{"HTTP_SEC_FETCH_SITE": "same-origin"}, {}])
def test_the_sites_own_fetch_and_a_tool_on_the_host_get_through(switch_2, site):
    """Our pages' fetch (same-origin, JSON) and a direct call with no Sec-Fetch-Site reach the policy and the switch."""
    r = Client().post("/power", BODY, content_type="application/json; charset=UTF-8", **site)
    assert (r.status_code, confirmed(r)) == (200, {"state": "off", "next_in": 10})
    assert switch_2.state.poe[3].admin is False


@pytest.mark.parametrize("path", ["/status", "/toggle"])
@pytest.mark.parametrize("opener", ["[", '{"port":'])
def test_a_body_nested_too_deeply_to_read_is_a_clean_400(switch_2_untouchable, path, opener):
    r = Client().post(path, data=opener * 100000, content_type="application/json")
    assert r.status_code == 400
    assert "expected a JSON body" in r.json()["error"]


@pytest.mark.parametrize("path", ["/status", "/toggle"])
def test_only_post_is_answered(switch_2_untouchable, path):
    assert Client().get(path).status_code == 405


# --- cycle_port: the site's own code power cycles a port, with no request ----------


WHY = "the FPGA did not restart with its Pi"


def test_cycle_port_power_cycles_an_access_port_without_asking_the_policy(switch_2, monkeypatch, caplog):
    said = []
    monkeypatch.setattr("snmp_switch.views.tell_board_page", lambda ref, line, power=None: said.append((ref.switch, ref.port, line)))
    with caplog.at_level(logging.INFO, "snmp_switch.views"):
        assert views.cycle_port(2, OTHER_PORT, WHY) == ["off", "on"]  # a port the policy does not offer
    assert policy.ASKED == []
    assert switch_2.state.poe[OTHER_PORT].admin is True
    assert said[0] == (2, OTHER_PORT, f"snmp: power cycle: {WHY}")
    assert [line for *_, line in said[1:]] == ["snmp: set power off", f"snmp: set power on, by the site's power cycle ({WHY})"]
    assert WHY in caplog.text and "result=['off', 'on']" in caplog.text


@pytest.mark.parametrize("port", [TRUNK_PORT, UPLINK_PORT])
def test_cycle_port_never_touches_a_trunk_or_the_uplink(switch_2_untouchable, port):
    with pytest.raises(switches.PoeNotABoardPort):
        views.cycle_port(2, port, WHY)


def test_cycle_port_shares_the_hold_with_toggle(legacy_switch):
    views.cycle_port(None, 9, WHY)
    assert legacy_switch == [("set", "9", "2"), ("set", "9", "1")]
    with pytest.raises(views.CycleHeld) as held:
        views.cycle_port(None, 9, WHY)
    assert held.value.wait == 60
    assert post("/toggle", {"port": "9"}).status_code == 429
    assert len(legacy_switch) == 2


def test_cycle_port_says_when_the_port_may_be_left_off(flaky_on, legacy_switch, caplog):
    flaky_on["on"] = 3  # every try
    with pytest.raises(views.CycleFailed, match="The port may be off"):
        views.cycle_port(None, 9, WHY)
    assert "result=error" in caplog.text
    assert views.cycle_port(None, 9, WHY) == ["off", "on"]  # the hold was given back


# --- /power: switch one port on or off (the switch dashboard's PoE toggle) ------

LOGGER = "snmp_switch.views"


def power(body, **headers):
    return Client().post("/power", data=json.dumps(body), content_type="application/json", **headers)


def poe_lines(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.getMessage().startswith("poe ")]


def test_off_then_on_sets_the_port(switch_2, monkeypatch):
    assert switch_2.state.poe[PORT].admin is True
    r = power({"switch": 2, "port": PORT, "on": False})
    assert (r.status_code, confirmed(r)) == (200, {"state": "off", "next_in": 10})
    assert switch_2.state.poe[PORT].admin is False
    caches["poe-rate-limit"].clear()
    r = power({"switch": 2, "port": str(PORT), "on": True})
    assert (r.status_code, confirmed(r)) == (200, {"state": "on", "next_in": 60})
    assert switch_2.state.poe[PORT].admin is True


def test_the_legacy_switch_is_set_too(legacy_switch):
    r = power({"port": 9, "on": False})
    assert (r.status_code, confirmed(r)) == (200, {"state": "off", "next_in": 10})
    assert legacy_switch == [("set", "9", "2")]


@pytest.mark.parametrize("on", [None, "true", 1, 0, "off", [], {}])
def test_on_must_be_a_json_boolean(switch_2_untouchable, on):
    r = power({"switch": 2, "port": PORT, "on": on})
    assert r.status_code == 400 and "'on'" in r.json()["error"]


def test_on_is_required(switch_2_untouchable):
    assert power({"switch": 2, "port": PORT}).status_code == 400


def test_a_bad_on_takes_no_ones_turn(legacy_switch):
    assert power({"port": 9, "on": "yes"}).status_code == 400
    assert power({"port": 9, "on": False}).status_code == 200


def test_a_port_the_site_does_not_offer_is_refused_and_never_written(switch_2_untouchable):
    policy.OFFERED.clear()
    r = power({"switch": 2, "port": PORT, "on": False})
    assert r.status_code == 403
    assert (2, PORT) in policy.ASKED


def test_an_unlisted_port_is_refused_and_never_written(switch_2_untouchable):
    r = power({"switch": 2, "port": 4, "on": False})  # an access port, but not offered
    assert r.status_code == 403


def test_a_trunk_is_refused_even_if_offered(switch_2_untouchable):
    policy.OFFERED.add((2, 51))
    assert power({"switch": 2, "port": 51, "on": False}).status_code == 403


def test_power_shares_the_limit_with_toggle(legacy_switch):
    assert post("/toggle", {"port": "9"}).status_code == 200
    r = power({"port": 9, "on": False})
    assert r.status_code == 429 and int(r["Retry-After"]) >= 1
    assert legacy_switch.count(("set", "9", "2")) == 1  # only toggle's own off


def test_toggle_after_power_is_limited_too(legacy_switch):
    assert power({"port": 9, "on": True}).status_code == 200
    assert post("/toggle", {"port": "9"}).status_code == 429


def test_a_failed_set_gives_the_turn_back(switch_2, monkeypatch):
    def refuse(self, port, on):
        raise NetgearSwitchError("timeout")
    with monkeypatch.context() as m:
        m.setattr(switches.SyncSwitch, "set_poe", refuse)
        r = power({"switch": 2, "port": PORT, "on": False})
    assert r.status_code == 502 and r.json()["error"].startswith("switch:")
    # the claim was released: the retry is not told to wait
    assert power({"switch": 2, "port": PORT, "on": False}).status_code == 200


def test_without_a_working_rate_limit_it_is_refused(legacy_switch):
    with override_settings(SNMP_SWITCH_RATE_LIMIT_CACHE=None):
        assert power({"port": 9, "on": False}).status_code == 503
    assert legacy_switch == []


def test_the_board_page_is_told(legacy_switch, monkeypatch):
    told = []
    monkeypatch.setattr("snmp_switch.views.notify_dcws", lambda *a: told.append(a))
    power({"port": 9, "on": False})
    assert [(ref.switch, ref.port, gs, state) for ref, gs, state in told] == [(None, 9, "set", "off")]


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_power_answers_only_post(switch_2_untouchable, method):
    assert getattr(Client(), method)("/power").status_code == 405


def test_status_and_toggle_still_work_with_the_decorator_change(legacy_switch):
    assert post("/status", {"port": "9"}).json() == {"state": "on"}
    assert post("/toggle", {"port": "9"}).json() == {"9": ["off", "on"]}


# --- the log line ------------------------------------------------------------


def test_one_info_line_with_who_what_and_result(legacy_switch, caplog):
    caplog.set_level(logging.INFO)
    power({"port": 9, "on": False}, HTTP_USER_AGENT="curl/8.0", REMOTE_ADDR="203.0.113.7")
    (line,) = poe_lines(caplog)
    assert line.levelno == logging.INFO
    assert line.getMessage() == "poe off switch=- port=9 from=203.0.113.7 ua=curl/8.0 result=off"


def test_the_switch_index_and_on_are_logged(switch_2, caplog):
    caplog.set_level(logging.INFO)
    power({"switch": 2, "port": PORT, "on": False}, REMOTE_ADDR="198.51.100.2")
    caches["poe-rate-limit"].clear()
    power({"switch": 2, "port": PORT, "on": True}, REMOTE_ADDR="198.51.100.2")
    assert [r.getMessage().split(" from=")[0] for r in poe_lines(caplog)] == [
        f"poe off switch=2 port={PORT}", f"poe on switch=2 port={PORT}"]
    assert poe_lines(caplog)[1].getMessage().endswith("result=on")


def test_the_address_is_nginx_s_real_ip_not_a_forged_forwarded_for(legacy_switch, caplog):
    """nginx appends the peer to a client-supplied X-Forwarded-For, so its first entry is the
    client's own claim; X-Real-IP is the peer nginx saw."""
    caplog.set_level(logging.INFO)
    power({"port": 9, "on": False}, HTTP_X_FORWARDED_FOR="1.1.1.1, 203.0.113.9",
          HTTP_X_REAL_IP="203.0.113.9", REMOTE_ADDR="unix")
    (line,) = poe_lines(caplog)
    assert " from=203.0.113.9 " in line.getMessage()
    assert "1.1.1.1" not in line.getMessage()


def test_the_remote_addr_is_the_fallback(legacy_switch, caplog):
    caplog.set_level(logging.INFO)
    power({"port": 9, "on": False})
    assert " from=127.0.0.1 " in poe_lines(caplog)[0].getMessage()


def test_the_user_agent_is_cut_to_200_and_loses_control_characters(legacy_switch, caplog):
    caplog.set_level(logging.INFO)
    power({"port": 9, "on": False}, HTTP_USER_AGENT="a\x00b\x1b[31mc\r\nINFO forged line" + "x" * 300)
    (line,) = poe_lines(caplog)
    message = line.getMessage()
    assert "\n" not in message and "\r" not in message and "\x00" not in message and "\x1b" not in message
    ua = message.split(" ua=")[1].rsplit(" result=", 1)[0]
    assert len(ua) == 200 and ua.startswith("ab[31mcINFO forged line")


def test_no_user_agent_is_a_dash(legacy_switch, caplog):
    caplog.set_level(logging.INFO)
    power({"port": 9, "on": False})
    assert " ua=- " in poe_lines(caplog)[0].getMessage()


def test_a_rate_limited_request_is_logged_as_such(legacy_switch, caplog):
    power({"port": 9, "on": False})
    caplog.set_level(logging.INFO)
    power({"port": 9, "on": True})
    (line,) = poe_lines(caplog)
    assert " result=rate-limited " in line.getMessage()


def test_a_failed_set_is_logged_without_the_error_text(switch_2, monkeypatch, caplog):
    def refuse(self, port, on):
        raise NetgearSwitchError("secret-looking detail")
    monkeypatch.setattr(switches.SyncSwitch, "set_poe", refuse)
    caplog.set_level(logging.INFO)
    power({"switch": 2, "port": PORT, "on": False})
    (line,) = poe_lines(caplog)
    assert line.getMessage().endswith("result=error NetgearSwitchError")
    assert "secret" not in line.getMessage()


@pytest.mark.parametrize("body", [{"port": 9, "on": "no"}, {"port": 99, "on": False}])
def test_a_request_that_never_got_to_a_write_is_not_logged_as_one(legacy_switch, caplog, body):
    caplog.set_level(logging.INFO)
    power(body)
    assert poe_lines(caplog) == []


def test_a_write_that_fails_unexpectedly_is_a_json_502_and_frees_the_port(switch_2_untouchable, monkeypatch):
    class Broken:
        def set(self, on):
            raise OSError("socket gone")

    monkeypatch.setattr("snmp_switch.views.open_port", lambda ref: Broken())
    r = power({"switch": 2, "port": PORT, "on": False})
    assert r.status_code == 502 and r.json()["error"] == "switch: the write failed (OSError); try again"
    assert power({"switch": 2, "port": PORT, "on": False}).status_code == 502  # not 429: the claim was released


# --- the board page, and the lease when the board loses power ------------------


def test_the_board_group_is_the_pis_hostname_switch_included():
    assert views.board_group(PortRef(2, 46)) == "pistat_pi-sw2-p46"
    assert views.board_group(PortRef(1, 46)) == "pistat_pi-sw1-p46"


def test_on_the_legacy_single_switch_the_group_is_the_port_alone():
    assert views.board_group(PortRef(None, 9)) == "pistat_pi9"


def received(group, action):
    """The messages a consumer joined to `group` receives while `action` runs (each read waits at most 0.2 s)."""
    layer = get_channel_layer()
    channel = async_to_sync(layer.new_channel)()
    async_to_sync(layer.group_add)(group, channel)
    action()

    async def drain():
        out = []
        while True:
            try:
                out.append(await asyncio.wait_for(layer.receive(channel), timeout=0.2))
            except asyncio.TimeoutError:
                return out

    try:
        return [m["message"] for m in async_to_sync(drain)()]
    finally:
        async_to_sync(layer.group_discard)(group, channel)


def received_messages(group, action):
    """As received(), the whole messages: their "power" too."""
    layer = get_channel_layer()
    channel = async_to_sync(layer.new_channel)()
    async_to_sync(layer.group_add)(group, channel)
    action()

    async def drain():
        out = []
        while True:
            try:
                out.append(await asyncio.wait_for(layer.receive(channel), timeout=0.2))
            except asyncio.TimeoutError:
                return out

    try:
        return async_to_sync(drain)()
    finally:
        async_to_sync(layer.group_discard)(group, channel)


@pytest.fixture()
def no_release(monkeypatch):
    started = []
    monkeypatch.setattr(views, "start_release", lambda *a: started.append(a))
    return started


def test_a_reset_reaches_the_board_page_that_listens_for_it(switch_2, no_release, monkeypatch):
    monkeypatch.setattr(views.time, "sleep", lambda seconds: None)
    messages = received(f"pistat_pi-sw2-p{PORT}", lambda: post("/toggle", {"switch": 2, "port": PORT}))
    assert messages == ["snmp: set power off", "snmp: set power on, by the Reset"]


def test_a_resets_messages_carry_what_happened_to_the_power_as_data(switch_2, no_release, monkeypatch):
    """Through the channel layer, as a board page gets them: the off and the on with their times and who, in "power";
    no "status", which the pages act on."""
    monkeypatch.setattr(views.time, "sleep", lambda seconds: None)
    before = time.time()
    off, on = received_messages(f"pistat_pi-sw2-p{PORT}", lambda: post("/toggle", {"switch": 2, "port": PORT}))
    assert off["message"] == "snmp: set power off" and set(off) == {"type", "message", "power"}
    assert off["power"]["event"] == "off" and set(off["power"]) == {"event", "at"}  # no due: no on owed at a time
    assert on["power"] == {"event": "on", "at": on["power"]["at"], "by": "reset"}
    assert before <= off["power"]["at"] <= on["power"]["at"] <= time.time()


def test_a_reset_is_not_heard_on_the_other_switchs_port(switch_2, no_release, monkeypatch):
    monkeypatch.setattr(views.time, "sleep", lambda seconds: None)
    assert received(f"pistat_pi-sw1-p{PORT}", lambda: post("/toggle", {"switch": 2, "port": PORT})) == []


def test_checking_the_state_tells_no_one(switch_2, no_release):
    assert received(f"pistat_pi-sw2-p{PORT}", lambda: post("/status", {"switch": 2, "port": PORT})) == []


def test_a_reset_releases_the_ports_lease(switch_2, no_release, monkeypatch):
    monkeypatch.setattr(views.time, "sleep", lambda seconds: None)
    assert post("/toggle", {"switch": 2, "port": PORT}).status_code == 200
    assert no_release == [(2, PORT, "power-cycle")]


def test_switching_off_releases_and_switching_on_does_not(switch_2, no_release):
    assert confirmed(post("/power", {"switch": 2, "port": PORT, "on": False})) == {"state": "off", "next_in": 10}
    assert no_release == [(2, PORT, "power-off")]
    caches["poe-rate-limit"].clear()  # the off took this port's turn
    assert confirmed(post("/power", {"switch": 2, "port": PORT, "on": True})) == {"state": "on", "next_in": 60}
    assert no_release == [(2, PORT, "power-off")]


class ScriptedPort:
    """A switch port whose set() answers are scripted: a state, or an exception to raise."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.sent = []  # the `on` of every set(), in order

    def set(self, on):
        self.sent.append(on)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture()
def scripted(switch_2_untouchable, monkeypatch, no_release):
    monkeypatch.setattr(views.time, "sleep", lambda seconds: None)

    def use(*answers):
        port = ScriptedPort(answers)
        monkeypatch.setattr(views, "open_port", lambda ref: port)
        return port
    return use


def test_a_reset_whose_off_the_switch_did_not_take_is_a_502_that_resets_nothing(scripted, no_release):
    port = scripted("on", "on")  # the switch answers "on" to the off
    r = post("/toggle", {"switch": 2, "port": PORT})
    assert r.status_code == 502
    assert "did not switch" in r.json()["error"] and "nothing was reset" in r.json()["error"]
    assert port.sent == [False, True]  # the on is still sent
    assert no_release == []
    assert caches["poe-rate-limit"]._cache == {}  # the claim was released
    assert post("/toggle", {"switch": 2, "port": PORT}).status_code == 502  # not a 429


def test_a_reset_whose_on_reads_back_as_nothing_is_not_a_success(scripted, no_release):
    scripted("off", *[None] * views.ON_ATTEMPTS)
    r = post("/toggle", {"switch": 2, "port": PORT})
    assert r.status_code == 502 and "The port may be off" in r.json()["error"]
    assert claims() == [] and owed.owed(PortRef(2, PORT)) is not None  # the port may be off: its on stays owed


@pytest.mark.parametrize("off, on, says", [
    ("off", "fails", "was switched off and the switch did not confirm switching it back on"),
    ("fails", "fails", "confirmed neither"),
    ("fails", "on", "may or may not have restarted"),
])
def test_a_failure_text_for_the_visitor_never_carries_the_switchs_error(scripted, off, on, says):
    lost = OSError(f"connect to {ADDRESS} failed")
    scripted(lost if off == "fails" else off, *([lost] * views.ON_ATTEMPTS if on == "fails" else [on]))
    r = post("/toggle", {"switch": 2, "port": PORT})
    assert r.status_code == 502 and ADDRESS not in r.json()["error"]
    assert says in r.json()["error"]


def test_an_off_without_an_answer_is_not_called_a_reset_that_did_not_happen(scripted):
    # the switch may have taken the off and only its answer was lost
    scripted(TimeoutError("no answer"), "on")
    error = post("/toggle", {"switch": 2, "port": PORT}).json()["error"]
    assert "nothing was reset" not in error and "the port is on" in error


def test_any_failure_to_read_the_state_is_a_502_with_a_fixed_text(switch_2_untouchable, monkeypatch, caplog):
    class Unreadable:
        def state(self):
            raise OSError(f"no route to {ADDRESS}")
    monkeypatch.setattr(views, "open_port", lambda ref: Unreadable())
    r = post("/status", {"switch": 2, "port": PORT})
    assert r.status_code == 502
    assert r.json()["error"].startswith("switch:") and ADDRESS not in r.json()["error"]
    assert ADDRESS in caplog.text


def test_a_reset_whose_on_failed_still_releases_the_board_lost_power(scripted, no_release):
    scripted("off", *[TimeoutError("no answer")] * views.ON_ATTEMPTS)
    assert post("/toggle", {"switch": 2, "port": PORT}).status_code == 502
    assert no_release == [(2, PORT, "power-cycle")]


def test_a_reset_whose_off_failed_releases_nothing(scripted, no_release):
    scripted(TimeoutError("no answer"), "on")
    assert post("/toggle", {"switch": 2, "port": PORT}).status_code == 502
    assert no_release == []


def test_an_off_the_switch_answers_on_releases_nothing(scripted, no_release):
    scripted("on", "on")
    assert confirmed(post("/power", {"switch": 2, "port": PORT, "on": False})) == {"state": "on", "next_in": 0}
    assert no_release == []
    # the port is as it was, so it is not held: the off can be tried again at once
    assert post("/power", {"switch": 2, "port": PORT, "on": False}).status_code == 200


def test_an_on_the_switch_answers_off_holds_nothing(scripted, no_release):
    scripted("off", "off")
    assert confirmed(post("/power", {"switch": 2, "port": PORT, "on": True})) == {"state": "off", "next_in": 0}
    # the port is as it was, so it is not held: the on can be tried again at once
    assert post("/power", {"switch": 2, "port": PORT, "on": True}).status_code == 200


def test_the_legacy_switch_has_no_lease_to_release(legacy_switch, no_release):
    assert post("/toggle", {"port": "9"}).status_code == 200
    assert no_release == []


# --- /link: enable or disable a port at the switch (the dashboard's link badge, Tim, 17 Oct 2026) ------------------


def link(body, **headers):
    return Client().post("/link", data=json.dumps(body), content_type="application/json", **headers)


def link_lines(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.getMessage().startswith("link ")]


def test_disable_then_enable_sets_the_ports_admin_state(switch_2):
    assert switch_2.state.ports[PORT].admin is True
    r = link({"switch": 2, "port": PORT, "enabled": False})
    assert (r.status_code, confirmed(r)) == (200, {"link": "disabled", "next_in": 10})
    assert switch_2.state.ports[PORT].admin is False
    # the short hold: enabling it again inside it is a 429 that names the link, and nothing is sent
    r = link({"switch": 2, "port": PORT, "enabled": True})
    assert r.status_code == 429 and 1 <= int(r["Retry-After"]) <= 10 and "the link of switch 2" in r.json()["error"]
    assert switch_2.state.ports[PORT].admin is False
    caches["poe-rate-limit"].clear()
    r = link({"switch": 2, "port": PORT, "enabled": True})
    assert (r.status_code, confirmed(r)) == (200, {"link": "enabled", "next_in": 60})
    assert switch_2.state.ports[PORT].admin is True


def test_the_link_and_the_power_are_held_apart(switch_2):
    assert link({"switch": 2, "port": PORT, "enabled": False}).status_code == 200
    assert power({"switch": 2, "port": PORT, "on": False}).status_code == 200
    assert link({"switch": 2, "port": PORT, "enabled": True}).status_code == 429
    caches["poe-rate-limit"].clear()
    assert link({"switch": 2, "port": PORT, "enabled": True}).status_code == 200


@pytest.mark.parametrize("enabled", [None, "true", 1, 0, "off", [], {}])
def test_enabled_must_be_a_json_boolean(switch_2_untouchable, enabled):
    r = link({"switch": 2, "port": PORT, "enabled": enabled})
    assert r.status_code == 400 and "'enabled'" in r.json()["error"]


def test_a_link_request_for_a_port_the_site_does_not_offer_is_refused(switch_2_untouchable):
    policy.OFFERED.clear()
    assert link({"switch": 2, "port": PORT, "enabled": False}).status_code == 403
    assert (2, PORT) in policy.ASKED


@pytest.mark.parametrize("port", [TRUNK_PORT, UPLINK_PORT, 49])
def test_the_gateway_trunk_and_the_uplink_can_never_be_disabled(switch_2_untouchable, port):
    """Disabling the trunk would cut the site off its own switch: refused before the site's policy is asked, whatever
    it would say, and nothing reaches the switch (switch_2_untouchable fails the test on any traffic)."""
    policy.OFFERED.add((2, port))
    assert link({"switch": 2, "port": port, "enabled": False}).status_code == 403
    assert caches["poe-rate-limit"]._cache == {}
    assert policy.ASKED == []  # refused by the switches file before the site's policy is asked


@pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
def test_a_link_request_from_anywhere_but_our_own_pages_is_refused(switch_2_untouchable, site):
    assert link({"switch": 2, "port": PORT, "enabled": False}, HTTP_SEC_FETCH_SITE=site).status_code == 403


def test_a_form_post_to_link_is_refused(switch_2_untouchable):
    r = Client().post("/link", data={"switch": 2, "port": PORT, "enabled": "false"})
    assert r.status_code == 403


def test_the_legacy_switch_has_no_link_control(legacy_switch):
    r = link({"port": 9, "enabled": False})
    assert r.status_code == 503 and "link control needs the switches file" in r.json()["error"]
    assert legacy_switch == []
    # the hold was given back: nothing happened
    assert caches["poe-rate-limit"]._cache == {}


def test_a_disable_the_switch_did_not_take_is_a_502_and_holds_nothing(switch_2, monkeypatch):
    from netgear_switch.errors import WriteVerificationError

    def refuse(self, port, enabled, **kw):
        raise WriteVerificationError(f"admin state for port {port} did not read back as {enabled}", before=None,
                                     after=None)
    with monkeypatch.context() as m:
        m.setattr(switches.SyncSwitch, "set_port_enabled", refuse)
        r = link({"switch": 2, "port": PORT, "enabled": False})
    assert r.status_code == 502 and r.json()["error"].startswith("switch:")
    assert switch_2.state.ports[PORT].admin is True
    assert link({"switch": 2, "port": PORT, "enabled": False}).status_code == 200


def test_one_info_line_per_link_request_and_the_board_page_is_told(switch_2, caplog, monkeypatch):
    told = []
    monkeypatch.setattr("snmp_switch.views.notify_dcws", lambda *a, **k: told.append((a, k)))
    caplog.set_level(logging.INFO)
    link({"switch": 2, "port": PORT, "enabled": False}, HTTP_X_REAL_IP="192.0.2.7", HTTP_USER_AGENT="ua")
    (line,) = link_lines(caplog)
    assert line.getMessage() == f"link disable switch=2 port={PORT} from=192.0.2.7 ua=ua result=disabled"
    assert [(a[1:], k) for a, k in told] == [(("set", "disabled"), {"what": "link"})]
    assert switch_2.community not in caplog.text


class ScriptedLinkPort:
    """A switch port whose set_link() answers are scripted: a state (or None: the port is not listed), or an
    exception to raise."""

    def __init__(self, answer):
        self.answer = answer

    def set_link(self, enabled):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture()
def scripted_link(switch_2_untouchable, monkeypatch):
    def use(answer):
        monkeypatch.setattr(views, "open_port", lambda ref: ScriptedLinkPort(answer))
    return use


def test_a_link_write_that_fails_unexpectedly_is_a_json_502_that_names_only_the_type(scripted_link):
    scripted_link(RuntimeError("secret detail"))
    r = link({"switch": 2, "port": PORT, "enabled": False})
    assert r.status_code == 502 and r.json() == {"error": "switch: the write failed (RuntimeError); try again"}
    assert caches["poe-rate-limit"]._cache == {}  # nothing changed, nothing held


def test_a_link_the_switch_reads_back_unchanged_is_answered_and_holds_nothing(scripted_link):
    scripted_link("enabled")
    assert confirmed(link({"switch": 2, "port": PORT, "enabled": False})) == {"link": "enabled", "next_in": 0}
    assert caches["poe-rate-limit"]._cache == {}


def test_a_port_the_switch_no_longer_lists_is_a_502_not_a_null(scripted_link):
    scripted_link(None)
    r = link({"switch": 2, "port": PORT, "enabled": False})
    assert r.status_code == 502 and "is not listed by the switch" in r.json()["error"]
    assert caches["poe-rate-limit"]._cache == {}


def test_the_sites_own_fetch_switches_the_link(switch_2):
    r = link({"switch": 2, "port": PORT, "enabled": False}, HTTP_SEC_FETCH_SITE="same-origin")
    assert (r.status_code, confirmed(r)) == (200, {"link": "disabled", "next_in": 10})


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_link_answers_only_post(switch_2_untouchable, method):
    assert getattr(Client(), method)("/link").status_code == 405


# --- a switch that answers with an error is a 502, never a null or a success --------------------------------------

ADDRESS = "192.0.2.77"  # a switch's management address: it must never reach a visitor


@pytest.fixture()
def snmp_v3(legacy_switch, monkeypatch):
    """The legacy switch through the real utils.py, with only pysnmp's get_cmd and set_cmd replaced: `answer` is the
    (errorIndication, errorStatus, errorIndex, varBinds) they return. Nothing is sent."""

    answer = {}
    params = {"host": ADDRESS, "username": "u", "authKey": "k" * 12, "privKey": "p" * 12, "oid": "1.3.6.1.2.1.105.1.1.1.3.1",
              "authProtocol": v3arch.asyncio.USM_AUTH_HMAC96_MD5, "privProtocol": v3arch.asyncio.USM_PRIV_CBC56_DES}

    async def cmd(*args):
        return answer["value"]

    monkeypatch.setattr(utils.v3arch.asyncio, "get_cmd", cmd)
    monkeypatch.setattr(utils.v3arch, "set_cmd", cmd)
    monkeypatch.setattr(switches, "mk_params", lambda: dict(params))
    monkeypatch.setattr(utils, "mk_params", lambda: dict(params))
    monkeypatch.setattr(switches, "snmp_get_state", utils.snmp_get_state)
    monkeypatch.setattr(switches, "snmp_set_state", utils.snmp_set_state)
    return answer


def timed_out():
    return (f"No SNMP response received before timeout from {ADDRESS}", 0, 0, [])


BROKEN_ANSWERS = {
    "errorIndication": timed_out,
    "errorStatus": lambda: (None, "noSuchName", 1, []),
    "unknown value": lambda: (None, 0, 0, [("oid", 7)]),
}


def assert_visitor_told_nothing_of_the_switch(r):
    assert r.status_code == 502
    error = r.json()["error"]
    assert error.startswith("switch:") and ADDRESS not in error and "timeout" not in error, error


@pytest.mark.parametrize("answer", BROKEN_ANSWERS.values(), ids=BROKEN_ANSWERS.keys())
def test_a_legacy_status_the_switch_answered_with_an_error_is_a_502_with_the_reason_logged(snmp_v3, answer, caplog):
    snmp_v3["value"] = answer()
    assert_visitor_told_nothing_of_the_switch(post("/status", {"port": "9"}))
    assert any(r.exc_info for r in caplog.records)  # the reason is in the log, with its chain


@pytest.mark.parametrize("answer", BROKEN_ANSWERS.values(), ids=BROKEN_ANSWERS.keys())
def test_a_legacy_toggle_the_switch_answered_with_an_error_is_a_502_and_holds_nothing(snmp_v3, answer):
    snmp_v3["value"] = answer()
    assert_visitor_told_nothing_of_the_switch(post("/toggle", {"port": "9"}))
    assert claims() == [] and owed.owed(PortRef(None, 9)) is not None  # the port may be off: its on stays owed


@pytest.mark.parametrize("answer", BROKEN_ANSWERS.values(), ids=BROKEN_ANSWERS.keys())
def test_a_legacy_power_the_switch_answered_with_an_error_is_a_502_and_holds_nothing(snmp_v3, answer):
    snmp_v3["value"] = answer()
    assert_visitor_told_nothing_of_the_switch(power({"port": 9, "on": False}))
    assert caches["poe-rate-limit"]._cache == {}


def test_the_utils_cli_fails_loud_when_the_switch_answers_with_an_error(snmp_v3, monkeypatch, capsys):
    snmp_v3["value"] = timed_out()
    monkeypatch.setattr("sys.argv", ["utils.py", "9"])
    assert utils.main() != 0
    assert "timeout" in capsys.readouterr().err


def test_the_utils_cli_still_reads_and_sets(snmp_v3, monkeypatch, capsys):
    snmp_v3["value"] = (None, 0, 0, [("oid", 1)])
    monkeypatch.setattr("sys.argv", ["utils.py", "9", "2"])
    assert utils.main() == 0
    assert "state='on'" in capsys.readouterr().out


def test_a_library_error_text_does_not_reach_the_visitor_but_is_logged(switch_2, monkeypatch, caplog):
    def refuse(self):
        raise NetgearSwitchError(f"connect to {ADDRESS} failed")
    monkeypatch.setattr(switches.SyncSwitch, "get_poe", refuse)
    assert_visitor_told_nothing_of_the_switch(post("/status", {"port": str(PORT), "switch": 2}))
    assert ADDRESS in caplog.text


@pytest.mark.parametrize("path, body", [("/status", {}), ("/power", {"on": False})])
def test_a_port_the_switch_does_not_list_as_poe_is_a_502_not_a_null(switch_2, monkeypatch, path, body):
    monkeypatch.setattr(switches.SyncSwitch, "get_poe", lambda self: [])
    r = post(path, {"port": str(PORT), "switch": 2} | body)
    assert r.status_code == 502 and "not listed" in r.json()["error"]


# --- the board page is told after the switch is done, and a page that cannot be told changes nothing ---------

class HungLayer:
    async def group_send(self, group, message):
        await asyncio.sleep(3600)


class BrokenLayer:
    async def group_send(self, group, message):
        raise ConnectionError(f"redis at {ADDRESS} is down")


@pytest.fixture(params=["broken", "hung", "missing"])
def board_page_down(request, monkeypatch):
    layer = {"broken": BrokenLayer(), "hung": HungLayer(), "missing": None}[request.param]
    monkeypatch.setattr(views, "get_channel_layer", lambda: layer)
    monkeypatch.setattr(views, "BOARD_PAGE_SECONDS", 0.05)


def test_a_board_page_that_cannot_be_told_does_not_stop_the_on(scripted, no_release, board_page_down, caplog):
    port = scripted("off", "on")
    r = post("/toggle", {"switch": 2, "port": PORT})
    assert (r.status_code, r.json()) == (200, {str(PORT): ["off", "on"]})
    assert port.sent == [False, True]
    assert no_release == [(2, PORT, "power-cycle")]
    assert any(r.exc_info for r in caplog.records)  # logged, not raised
    assert post("/toggle", {"switch": 2, "port": PORT}).status_code == 429  # the claim is held as for a cycle


def test_a_board_page_that_cannot_be_told_does_not_stop_the_sites_own_cycle(scripted, board_page_down):
    port = scripted("off", "on")
    assert views.cycle_port(2, PORT, WHY) == ["off", "on"]
    assert port.sent == [False, True]


def test_a_board_page_that_cannot_be_told_still_leaves_a_failed_cycle_released(scripted, board_page_down):
    scripted("off", *[TimeoutError("no answer")] * views.ON_ATTEMPTS)
    assert post("/toggle", {"switch": 2, "port": PORT}).status_code == 502
    assert claims() == [] and owed.owed(PortRef(2, PORT)) is not None  # the port may be off: its on stays owed


def test_a_board_page_that_cannot_be_told_does_not_stop_a_power_answer(scripted, no_release, board_page_down):
    scripted("off", "off")
    assert confirmed(power({"switch": 2, "port": PORT, "on": False})) == {"state": "off", "next_in": 10}
    assert no_release == [(2, PORT, "power-off")]


def test_a_board_page_that_cannot_be_told_does_not_stop_a_link_answer(switch_2, board_page_down):
    assert confirmed(link({"switch": 2, "port": PORT, "enabled": False})) == {"link": "disabled", "next_in": 10}


def test_the_board_page_is_told_only_after_the_switch_is_done(scripted, no_release, monkeypatch):
    seen = []
    port = scripted("off", "on")
    real_set = port.set
    port.set = lambda on: (seen.append(("switch", on)), real_set(on))[1]
    monkeypatch.setattr(views, "tell_board_page", lambda ref, line, power=None: seen.append(("page", line)))
    views.cycle_port(2, PORT, WHY)
    assert seen == [("switch", False), ("switch", True),
                    ("page", f"snmp: power cycle: {WHY}"), ("page", "snmp: set power off"),
                    ("page", f"snmp: set power on, by the site's power cycle ({WHY})")]


# --- no community: nothing is claimed, whichever view ------------------------------------------------------------

@pytest.mark.parametrize("path, body", [("/toggle", {}), ("/power", {"on": False}), ("/link", {"enabled": False})])
def test_without_a_community_nothing_is_claimed(switch_2_untouchable, monkeypatch, path, body):
    monkeypatch.delenv("FPGAS_SWITCH_COMMUNITY_2")
    r = post(path, {"switch": 2, "port": PORT} | body)
    assert r.status_code == 503 and "community" in r.json()["error"]
    assert caches["poe-rate-limit"]._cache == {}


# --- utils.mk_params: the legacy switch's SNMPv3 settings ----------------------------------------------------------

SECRET = "s3cret-value"
asyncio_v3 = v3arch.asyncio


@pytest.fixture()
def snmp_env(monkeypatch):
    for name, value in {"HOST": ADDRESS, "USERNAME": "u", "OID": "1.3.6", "AUTH_PROTOCOL": "MD5", "AUTHKEY": SECRET,
                        "PRIV_PROTOCOL": "DES", "PRIVKEY": SECRET}.items():
        monkeypatch.setenv(f"SNMP_SWITCH_{name}", value)
    return monkeypatch


@pytest.mark.parametrize("auth, priv, want_auth, want_priv", [
    ("MD5", "DES", asyncio_v3.USM_AUTH_HMAC96_MD5, asyncio_v3.USM_PRIV_CBC56_DES),  # production
    ("SHA512", "AES128", asyncio_v3.USM_AUTH_HMAC384_SHA512, asyncio_v3.USM_PRIV_CFB128_AES),  # production
    ("SHA", "AES", asyncio_v3.USM_AUTH_HMAC96_SHA, asyncio_v3.USM_PRIV_CFB128_AES),
    ("NoAuth", "NoPriv", asyncio_v3.USM_AUTH_NONE, asyncio_v3.USM_PRIV_NONE),
    ("SHA256", "AES192BLMT", asyncio_v3.USM_AUTH_HMAC192_SHA256, asyncio_v3.USM_PRIV_CFB192_AES_BLUMENTHAL),
    ("SHA384", "AES256BLMT", asyncio_v3.USM_AUTH_HMAC256_SHA384, asyncio_v3.USM_PRIV_CFB256_AES_BLUMENTHAL),
    ("SHA224", "3DES", asyncio_v3.USM_AUTH_HMAC128_SHA224, asyncio_v3.USM_PRIV_CBC168_3DES),
])
def test_the_protocols_map_to_the_constants_pysnmp_has(snmp_env, auth, priv, want_auth, want_priv):
    snmp_env.setenv("SNMP_SWITCH_AUTH_PROTOCOL", auth)
    snmp_env.setenv("SNMP_SWITCH_PRIV_PROTOCOL", priv)
    params = utils.mk_params()
    assert (params["authProtocol"], params["privProtocol"]) == (want_auth, want_priv)
    assert (params["host"], params["username"], params["oid"]) == (ADDRESS, "u", "1.3.6")


@pytest.mark.parametrize("name", ["HOST", "USERNAME", "OID", "AUTH_PROTOCOL", "PRIV_PROTOCOL", "AUTHKEY", "PRIVKEY"])
def test_a_missing_setting_names_the_variable(snmp_env, name):
    snmp_env.delenv(f"SNMP_SWITCH_{name}")
    with pytest.raises(utils.PoeConfigError, match=f"SNMP_SWITCH_{name} is not set"):
        utils.mk_params()


@pytest.mark.parametrize("name", ["AUTH_PROTOCOL", "PRIV_PROTOCOL"])
def test_a_protocol_there_is_no_constant_for_is_refused_without_its_value(snmp_env, name):
    snmp_env.setenv(f"SNMP_SWITCH_{name}", SECRET)
    with pytest.raises(utils.PoeConfigError, match=f"SNMP_SWITCH_{name} is not one of") as e:
        utils.mk_params()
    assert SECRET not in str(e.value)


def test_a_key_is_not_needed_by_no_auth_and_no_priv(snmp_env):
    snmp_env.setenv("SNMP_SWITCH_AUTH_PROTOCOL", "NoAuth")
    snmp_env.setenv("SNMP_SWITCH_PRIV_PROTOCOL", "NoPriv")
    snmp_env.delenv("SNMP_SWITCH_AUTHKEY")
    snmp_env.delenv("SNMP_SWITCH_PRIVKEY")
    assert utils.mk_params()["privProtocol"] == asyncio_v3.USM_PRIV_NONE


def test_an_unconfigured_legacy_switch_is_a_503_naming_the_variable(snmp_env):
    snmp_env.delenv("SNMP_SWITCH_OID")
    policy.OFFERED.add((None, 9))
    r = post("/status", {"port": "9"})
    assert r.status_code == 503 and "SNMP_SWITCH_OID" in r.json()["error"]


def test_the_utils_cli_test_option_prints_no_secret(snmp_env, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["utils.py", "--test", "9"])
    assert utils.main() == 0
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err and "authKey" in out.out


def test_the_utils_cli_names_a_missing_variable_and_fails(snmp_env, monkeypatch, capsys):
    snmp_env.delenv("SNMP_SWITCH_HOST")
    monkeypatch.setattr("sys.argv", ["utils.py", "9"])
    assert utils.main() == 1
    assert "SNMP_SWITCH_HOST" in capsys.readouterr().err
