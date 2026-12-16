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


@pytest.fixture(autouse=True)
def stopped(monkeypatch):
    """A refused connect ends the process with SIGTERM: in a test it is only recorded, never sent to pytest."""
    calls = []
    monkeypatch.setattr(switch_poller, "stop_process", lambda: calls.append(1))
    return calls


def test_a_refused_login_ends_the_process(stopped, caplog):
    client, clock, broker = make()
    broker.on_connect(client, None, mqtt.ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=0), None)
    assert stopped == []
    # 135, "Not authorized": what mosquitto answers a wrong password with
    broker.on_connect(client, None, mqtt.ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=135), None)
    assert stopped == [1]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL] == [
        "the broker refused the switch poller: Not authorized"]


class Started(Exception):
    """Raised by the test client's connect_async: the command has set everything up and is about to connect."""


@override_settings(SWITCH_POLLER_SITE="welland", FLEET_MQTT=LOGIN)
def test_the_command_connects_with_the_login_and_a_refused_login_ends_the_process(monkeypatch, stopped):
    """The client the command connects has the login, and its on_connect is the one that ends the process on a refused
    login: the outage logging's callbacks and the login's stop are one callback, so neither can replace the other."""
    made = []

    class Client(mqtt.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

        def connect_async(self, *args, **kwargs):
            raise Started

    spec = type("Spec", (), {"index": 1, "mgmt_host": "192.0.2.1"})()
    monkeypatch.setattr(switch_poller, "configured_specs", lambda: [spec])
    monkeypatch.setattr(switch_poller, "switch_community", lambda s: "made-up")
    monkeypatch.setattr(switch_poller, "NetsnmpCliClient", lambda *a, **k: object())
    monkeypatch.setattr(switch_poller.gateway, "read_with_retry", lambda *a: {})
    monkeypatch.setattr(switch_poller.mqtt, "Client", Client)
    with pytest.raises(Started):
        call_command("switch_poller")
    client, = made
    assert client._username == LOGIN["username"].encode() and client._password == LOGIN["password"].encode()
    # the link's own callbacks, so a later on_connect cannot have replaced its connect state and outage logging
    assert all(isinstance(getattr(client, name).__self__, switch_poller.Broker)
               for name in ("on_connect", "on_connect_fail", "on_disconnect", "on_publish"))
    client.on_connect(client, None, mqtt.ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=0), None)
    assert stopped == []
    client.on_connect(client, None, mqtt.ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=135), None)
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


# --- the MQTT link: what it says when the broker is away ---

class FakeClock:
    now = 1000.0

    def __call__(self):
        return self.now


class FakeInfo:
    def __init__(self, rc, mid):
        self.rc, self.mid = rc, mid

    def is_published(self):
        # paho's own: it raises for any message whose publish() left rc > 0, and a qos 1 publish made while
        # disconnected leaves MQTT_ERR_NO_CONN there for good
        if self.rc == mqtt.MQTT_ERR_QUEUE_SIZE:
            raise ValueError("Message is not queued due to ERR_QUEUE_SIZE")
        if self.rc > 0:
            raise RuntimeError("Message publish failed")
        return False


class FakeClient:
    """What the link uses of paho's client, behaving like it: publish() hands out a mid; the broker's confirmation
    reaches on_publish in paho's thread, which can be before publish() has returned."""

    def __init__(self):
        self.connected, self.rc, self.mid = False, mqtt.MQTT_ERR_NO_CONN, 0
        self.confirm_early = False
        self.during_publish = lambda: None
        self.on_publish = None

    def is_connected(self):
        return self.connected

    def publish(self, topic, payload, qos):
        self.during_publish()
        self.mid += 1
        info = FakeInfo(self.rc, self.mid)
        if self.confirm_early and self.rc == mqtt.MQTT_ERR_SUCCESS:
            self.confirm(info.mid)
        return info

    def confirm(self, mid):
        self.on_publish(self, None, mid, ReasonCode(PacketTypes.PUBACK, "Success"), None)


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
    broker.publish(RECORD)
    client.confirm(1)
    broker.publish(RECORD)
    assert "2 waiting" in caplog.records[-1].getMessage()


def test_a_record_published_while_the_broker_is_away_does_not_raise_and_is_not_lost(caplog):
    # paho's MQTTMessageInfo.is_published() raises for rc > 0, which is what a qos 1 publish while disconnected has
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    broker.publish(RECORD)
    clock.now += OUTAGE_LOG_SECONDS
    broker.tick()
    go_connected(client, broker)
    assert "1 waiting" in caplog.text and "MQTT connected to broker.example:1883" in caplog.text


@pytest.mark.parametrize("early", [False, True])
def test_a_long_run_while_connected_leaves_nothing_behind(early):
    client, clock, broker = make()
    go_connected(client, broker)
    client.rc, client.confirm_early = mqtt.MQTT_ERR_SUCCESS, early
    for mid in range(1, 1001):
        broker.publish(RECORD)
        if not early:
            client.confirm(mid)
    assert not broker.unconfirmed and not broker.early


def test_a_confirmation_that_comes_before_publish_returned_is_not_counted_as_waiting(caplog):
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    go_connected(client, broker)
    client.rc, client.confirm_early = mqtt.MQTT_ERR_SUCCESS, True
    broker.publish(RECORD)
    assert broker.waiting() == 0 and "(sent to the broker)" in caplog.text


def test_publish_is_not_called_with_the_lock_held():
    client, clock, broker = make()
    client.during_publish = lambda: pytest.fail("lock held") if broker.lock.locked() else None
    broker.publish(RECORD)


def test_a_record_the_client_took_but_could_not_send_is_queued_not_an_error(caplog):
    # nothing after publish() has taken the message may raise: the change would be published a second time
    caplog.set_level(logging.INFO)
    client, clock, broker = make()
    client.rc = mqtt.MQTT_ERR_CONN_LOST
    broker.publish(RECORD)
    assert "queued, 1 waiting" in caplog.text


def test_a_record_that_does_not_serialise_raises_before_anything_is_handed_to_paho():
    client, clock, broker = make()
    with pytest.raises(TypeError):
        broker.publish({"switch": 2, "port": 3, "link": object()})
    assert client.mid == 0


def test_an_exception_in_on_publish_is_logged_and_does_not_reach_paho(caplog):
    client, clock, broker = make()
    broker.on_publish(client, None, [], None, None)  # an unhashable mid: the callback itself fails
    assert "callback on_publish failed" in caplog.text


def test_a_real_client_that_never_connected_queues_and_the_lines_come(caplog):
    caplog.set_level(logging.INFO)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)  # no connect call: no network
    clock = FakeClock()
    broker = switch_poller.Broker(client, "t", "broker.example", 1883, clock=clock)
    broker.publish(RECORD)
    broker.publish(RECORD)
    lines = [r.getMessage() for r in caplog.records if "link down" in r.getMessage()]
    assert "queued, 1 waiting" in lines[0] and "queued, 2 waiting" in lines[1]
    clock.now += OUTAGE_LOG_SECONDS
    broker.tick()
    assert "still not connected" in caplog.text and "2 waiting" in caplog.text
    client.on_connect(client, None, mqtt.ConnectFlags(False), connack(), None)
    assert "MQTT connected to broker.example:1883" in caplog.text and "2 waiting" in caplog.text
    client.on_publish(client, None, 1, ReasonCode(PacketTypes.PUBACK, "Success"), None)
    assert broker.waiting() == 1


def test_a_refused_connect_keeps_its_reason_when_paho_then_calls_on_disconnect(caplog):
    client, clock, broker = make()
    broker.on_connect(client, None, mqtt.ConnectFlags(False), connack("Not authorized"), None)
    go_away(client, broker, "Unspecified error")  # what paho calls after a refused CONNACK
    clock.now += OUTAGE_LOG_SECONDS
    broker.tick()
    again = [r.getMessage() for r in caplog.records if "still not connected" in r.getMessage()]
    assert len(again) == 1 and "Not authorized" in again[0] and "Unspecified error" not in again[0]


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
