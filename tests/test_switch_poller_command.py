"""The switch_poller management command: its systemd notifications, and that it refuses to start unconfigured."""

import logging
import socket

import paho.mqtt.client as mqtt
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from snmp_switch.management.commands import switch_poller
from snmp_switch.poller import OUTAGE_LOG_SECONDS, duration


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


@override_settings(SWITCH_POLLER_SITE="welland")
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


# --- the MQTT link: what it says when the broker is away ---

class FakeClock:
    now = 1000.0

    def __call__(self):
        return self.now


class FakeInfo:
    def __init__(self, rc):
        self.rc, self.done = rc, False

    def is_published(self):
        return self.done


class FakeClient:
    """What the link uses of paho's client."""

    def __init__(self):
        self.connected, self.rc, self.infos = False, mqtt.MQTT_ERR_NO_CONN, []

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload, qos):
        self.infos.append(FakeInfo(self.rc))
        return self.infos[-1]


RECORD = {"switch": 2, "port": 3, "link": "down"}


def make(client=None):
    client, clock = client or FakeClient(), FakeClock()
    return client, clock, switch_poller.Broker(client, "fpgas/welland/gw/port", "broker.example", 1883, clock=clock)


def connack(name="Success"):
    return ReasonCode(PacketTypes.CONNACK, name)


def go_connected(client, broker):
    client.connected = True
    broker.on_connect(client, None, mqtt.ConnectFlags(False), connack(), None)  # the VERSION2 signature


def go_away(client, broker, name="Unspecified error"):
    client.connected = False
    broker.on_disconnect(client, None, mqtt.DisconnectFlags(False), ReasonCode(PacketTypes.DISCONNECT, name), None)


def test_the_callbacks_are_the_ones_the_client_calls_in_version_2(caplog):
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    broker = switch_poller.Broker(client, "t", "broker.example", 1883, clock=FakeClock())
    caplog.set_level(logging.INFO)
    client.on_connect(client, None, mqtt.ConnectFlags(False), connack(), None)
    client.on_disconnect(client, None, mqtt.DisconnectFlags(False), ReasonCode(PacketTypes.DISCONNECT, "Normal disconnection"), None)
    client.on_connect_fail(client, None)
    assert broker.connected is False
    assert "connected to broker.example:1883" in caplog.text and "Normal disconnection" in caplog.text


def test_a_record_published_while_the_broker_is_away_is_logged_as_queued_with_the_number_waiting(caplog):
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    broker.publish(RECORD)
    broker.publish(RECORD)
    lines = [r.getMessage() for r in caplog.records if "link down" in r.getMessage()]
    assert "queued" in lines[0] and "1 waiting" in lines[0]
    assert "2 waiting" in lines[1] and "sent" not in lines[1]


def test_a_record_published_while_connected_is_logged_as_sent(caplog):
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    go_connected(client, broker)
    client.rc = mqtt.MQTT_ERR_SUCCESS
    broker.publish(RECORD)
    assert "switch 2 port 3: link down (sent to the broker)" in caplog.text


def test_a_publish_the_client_refused_is_an_error_and_not_a_sent_record():
    client, clock, broker = make()
    client.rc = mqtt.MQTT_ERR_QUEUE_SIZE
    with pytest.raises(RuntimeError, match="queue"):
        broker.publish(RECORD)


def test_a_record_the_broker_confirmed_is_no_longer_waiting(caplog):
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    broker.publish(RECORD)
    client.infos[0].done = True
    broker.publish(RECORD)
    assert "1 waiting" in caplog.records[-1].getMessage()


def test_a_failed_connect_is_logged_with_its_reason_once_per_outage_and_then_every_interval(caplog):
    client, clock, broker = make()
    for _ in range(3):
        try:
            raise ConnectionRefusedError(111, "Connection refused")
        except OSError:  # paho calls on_connect_fail from inside its except block
            broker.on_connect_fail(client, None)
        clock.now += 1
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "MQTT broker broker.example:1883: connect failed (ConnectionRefusedError: [Errno 111] Connection refused)"]
    clock.now += OUTAGE_LOG_SECONDS
    broker.tick()
    broker.tick()
    again = [r.getMessage() for r in caplog.records if "still not connected" in r.getMessage()]
    assert len(again) == 1 and f"for {duration(OUTAGE_LOG_SECONDS + 3)}" in again[0]
    assert "ConnectionRefusedError" in again[0] and "0 waiting" in again[0]


def test_a_broker_that_refuses_the_connection_is_a_failed_connect_with_the_brokers_reason(caplog):
    client, clock, broker = make()
    broker.on_connect(client, None, mqtt.ConnectFlags(False), connack("Not authorized"), None)
    assert broker.connected is False
    assert "Not authorized" in caplog.text and "connect failed" in caplog.text


def test_a_disconnect_is_logged_with_its_reason_and_repeated_until_the_broker_is_back(caplog):
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    go_connected(client, broker)
    go_away(client, broker, "Keep alive timeout")
    assert "disconnected (Keep alive timeout)" in caplog.text
    broker.publish(RECORD)
    for _ in range(2):
        clock.now += OUTAGE_LOG_SECONDS
        broker.tick()
    again = [r.getMessage() for r in caplog.records if "still not connected" in r.getMessage()]
    assert len(again) == 2 and "Keep alive timeout" in again[0] and "1 waiting" in again[1]
    clock.now += 5
    go_connected(client, broker)
    assert f"connected to broker.example:1883 after {duration(2 * OUTAGE_LOG_SECONDS + 5)} away" in caplog.text
    clock.now += 5 * OUTAGE_LOG_SECONDS
    broker.tick()
    assert len([r for r in caplog.records if "still not connected" in r.getMessage()]) == 2


def test_a_broker_that_was_never_reached_is_logged_when_the_first_interval_has_passed(caplog):
    client, clock, broker = make()
    broker.tick()
    assert not caplog.records
    clock.now += OUTAGE_LOG_SECONDS
    broker.tick()
    assert "never connected" in caplog.text or "not connected yet" in caplog.text


def test_an_exception_in_a_callback_is_logged_and_does_not_reach_paho(caplog):
    client, clock, broker = make()
    broker.on_connect(client, None, None, None, None)  # no reason code: the callback itself fails
    assert "callback on_connect failed" in caplog.text and "Traceback" in caplog.text


def test_the_loop_checks_the_broker_after_each_poll(monkeypatch):
    monkeypatch.setattr(switch_poller, "notify", lambda state: None)

    class Broker:
        ticks = 0

        def tick(self):
            self.ticks += 1

    broker = Broker()
    switch_poller.run(FakePoller(), 2.0, polls=3, sleep=lambda s: None, clock=lambda: 0.0, broker=broker)
    assert broker.ticks == 3
