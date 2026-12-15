"""The switch_poller management command: its systemd notifications, and that it refuses to start unconfigured."""

import socket

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from snmp_switch.management.commands import switch_poller


def test_notify_sends_one_datagram_to_the_socket_systemd_gave(tmp_path, monkeypatch):
    path = str(tmp_path / "notify")
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
        server.bind(path)
        monkeypatch.setenv("NOTIFY_SOCKET", path)
        switch_poller.notify("WATCHDOG=1")
        assert server.recv(100) == b"WATCHDOG=1"


def test_notify_without_systemd_does_nothing(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    switch_poller.notify("READY=1")


def test_it_will_not_start_without_a_site_name(monkeypatch):
    with pytest.raises(CommandError, match="SWITCH_POLLER_SITE"):
        call_command("switch_poller")


LOGIN = {"host": "127.0.0.1", "port": 1883, "username": "fpgas-gateway", "password": "the-gateways-own"}


@pytest.mark.parametrize("missing", ["username", "password"])
def test_it_will_not_start_without_the_broker_login(monkeypatch, missing):
    """The broker drops an anonymous client's port records (fpgas.online-site issue 258): no login, no poller, and the
    message names the infra change that writes it."""
    broker = {k: v for k, v in LOGIN.items() if k != missing}
    with override_settings(SWITCH_POLLER_SITE="welland", FLEET_MQTT=broker), \
            pytest.raises(CommandError, match=f'"{missing}".*infra pull request 388'):
        call_command("switch_poller")
    assert "username" in switch_poller.FLEET_MQTT_KEYS  # what fpgas.online-infra checks for


def test_a_refused_login_ends_the_process(monkeypatch):
    import paho.mqtt.client as mqtt
    stopped = []
    monkeypatch.setattr(switch_poller, "stop_process", lambda: stopped.append(1))
    switch_poller.on_connect(None, None, {}, mqtt.ReasonCode(mqtt.PacketTypes.CONNACK, identifier=0), None)
    assert stopped == []
    # 135, "Not authorized": what mosquitto answers a wrong password with
    switch_poller.on_connect(None, None, {}, mqtt.ReasonCode(mqtt.PacketTypes.CONNACK, identifier=135), None)
    assert stopped == [1]


@override_settings(SWITCH_POLLER_SITE="welland", FLEET_MQTT=LOGIN)
def test_it_will_not_start_without_switches(monkeypatch):
    monkeypatch.delenv("FPGAS_SWITCHES_CONFIG", raising=False)
    with pytest.raises(CommandError, match="no per-port-VLAN switches"):
        call_command("switch_poller")


class FakePoller:
    def __init__(self):
        self.polls = 0
        self.totals = {}

    def poll_once(self):
        self.polls += 1


def test_the_loop_feeds_the_watchdog_after_each_poll_and_keeps_the_period(monkeypatch):
    told, slept = [], []
    monkeypatch.setattr(switch_poller, "notify", told.append)
    clock = iter([0.0, 0.5, 10.0, 12.5])  # the first poll takes 0.5 s, the second 2.5 s
    poller = FakePoller()
    switch_poller.run(poller, 2.0, polls=2, sleep=slept.append, clock=lambda: next(clock))
    assert poller.polls == 2 and told == ["WATCHDOG=1", "WATCHDOG=1"]
    assert slept == [1.5, 0.0]


def test_an_exception_from_a_poll_ends_the_loop_and_feeds_no_watchdog(monkeypatch):
    told = []
    monkeypatch.setattr(switch_poller, "notify", told.append)

    class Broken(FakePoller):
        def poll_once(self):
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        switch_poller.run(Broken(), 2.0, polls=1, sleep=lambda s: None, clock=lambda: 0.0)
    assert told == []
