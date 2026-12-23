"""Long-running switch port poller (snmp_switch.poller): run under systemd, ``Type=notify`` with a watchdog.

Each port change is published as JSON on MQTT topic ``fpgas/<site>/gw/port`` (the broker the fleet consumer reads),
and the site turns it into the board page's status line, the switch dashboard's update and the registry record.

Settings the site supplies:

- ``SWITCH_POLLER_SITE``: the site name in the topic ("welland"); required.
- ``FLEET_MQTT``: ``{"host": ..., "port": ..., "username": ..., "password": ...}``, the broker (the fleet consumer's)
  and the gateway services' login on it. The broker takes from an anonymous client only Pi records, so without the
  login every port record would be dropped (fpgas.online-site issue 258): the poller does not start without it.
- ``SWITCH_POLL_SECONDS``: the period, default 2.
- ``SNMP_SWITCH_LEASE_RELEASE``: whether releases run (snmp_switch.release).
"""

import functools
import json
import logging
import os
import signal
import socket
import sys
import threading
import time

import paho.mqtt.client as mqtt
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from netgear_switch.transport.sync.snmp_netsnmp_cli import NetsnmpCliClient

from snmp_switch import gateway, owed
from snmp_switch.poller import OUTAGE_LOG_SECONDS, Poller, board_ports, duration, request_oids
from snmp_switch.release import release_port_lease
from snmp_switch.switches import LibraryPort, PortRef, configured_specs, library_switch, switch_community

log = logging.getLogger(__name__)

DEFAULT_PERIOD = 2
SNMP_TIMEOUT = 2
# one summary line in the journal every this many polls
SUMMARY_POLLS = 300
# The keys of FLEET_MQTT this command reads: fpgas.online-infra checks for "username" before it gives the site the
# broker login, so that a gateway never runs a poller whose records the broker would drop (fpgas.online-site issue 258).
FLEET_MQTT_KEYS = ("host", "port", "username", "password")


def stop_process():
    """End the process from paho's thread; systemd starts it again (Restart=always)."""
    os.kill(os.getpid(), signal.SIGTERM)


def notify(state):
    """sd_notify(3) without a dependency: one datagram to $NOTIFY_SOCKET, when systemd gave one."""
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):
        path = "\0" + path[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect(path)
        s.sendall(state.encode())


def guarded(method):
    """A paho callback runs in paho's thread, where an exception ends the thread and with it every reconnect and
    every queued record, with nothing in the journal: log it and carry on."""

    @functools.wraps(method)
    def wrapper(self, *args):
        try:
            return method(self, *args)
        except Exception:
            log.exception("MQTT callback %s failed", method.__name__)

    return wrapper


class Broker:
    """The MQTT link in the journal: connect, failed connect and disconnect with the reason, the same repeated line
    as the poller's outages while the broker is away, and for each record whether it was sent or only queued (paho
    keeps it in memory, and it is lost if this service restarts). The callbacks are paho's CallbackAPIVersion.VERSION2
    ones and run in paho's thread; ``tick`` is called from the poll loop."""

    def __init__(self, client, topic, host, port, clock=time.monotonic):
        self.client, self.topic, self.where, self.clock = client, topic, f"{host}:{port}", clock
        self.lock = threading.Lock()
        self.connected = False
        self.since = self.logged = clock()  # connect_async has just been called: away since now
        self.said = False  # whether this outage has had its first line
        self.reason = "not connected yet"
        # The mids of the records not yet confirmed by the broker, and the mids confirmed (in paho's thread) before
        # publish() had returned their own. Each record adds its mid to one and the confirmation takes it from the
        # other, so neither grows while the link works. (MQTTMessageInfo.is_published() is not used: it raises for
        # any message published while disconnected, whose rc stays MQTT_ERR_NO_CONN.)
        self.unconfirmed, self.early = set(), set()
        client.on_connect, client.on_connect_fail, client.on_disconnect, client.on_publish = (
            self.on_connect, self.on_connect_fail, self.on_disconnect, self.on_publish)

    def waiting(self):
        return len(self.unconfirmed)

    def _away(self, what, reason):
        """Under the lock: the broker is not there. The first line of an outage is written at once, the repeats by
        ``tick``: paho retries with a growing delay, and each retry would otherwise be a line."""
        now = self.clock()
        if self.connected:
            self.connected, self.since, self.said = False, now, False
        self.reason = reason
        if not self.said:
            self.said, self.logged = True, now
            log.warning("MQTT broker %s: %s (%s)", self.where, what, reason)

    @guarded
    def on_connect(self, client, userdata, flags, reason_code, properties):
        with self.lock:
            if not reason_code.is_failure:
                length = self.clock() - self.since
                self.connected, self.said = True, False
                log.info("MQTT connected to %s after %s away; %d waiting", self.where, duration(length),
                         self.waiting())
                return
            self._away("connect failed", f"refused by the broker: {reason_code}")
        # A refused login does not get better by trying again: say so and stop, rather than poll on with every record
        # waiting in a queue that will never drain. Outside the lock: the signal ends the process.
        log.critical("the broker refused the switch poller: %s", reason_code)
        stop_process()

    @guarded
    def on_connect_fail(self, client, userdata):
        # paho calls this from inside its `except OSError`: the reason is the exception being handled
        exc = sys.exception()
        with self.lock:
            self._away("connect failed", f"{type(exc).__name__}: {exc}" if exc else "no reason given by paho")

    @guarded
    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        with self.lock:
            # after a refused CONNACK paho calls this too, with "Unspecified error": that must not replace the
            # reason the failed connect already gave
            if self.connected:
                self._away("disconnected", str(reason_code))

    @guarded
    def on_publish(self, client, userdata, mid, reason_code, properties):
        with self.lock:
            if mid in self.unconfirmed:
                self.unconfirmed.discard(mid)
            else:
                self.early.add(mid)  # confirmed before publish() returned: publish() takes it from here

    @guarded
    def tick(self):
        """Log the outage again when OUTAGE_LOG_SECONDS have passed since the last line about it."""
        with self.lock:
            now = self.clock()
            if not self.connected and now - self.logged >= OUTAGE_LOG_SECONDS:
                self.logged = now
                log.warning("MQTT broker %s: still not connected for %s (%s); %d waiting", self.where,
                            duration(now - self.since), self.reason, self.waiting())

    def publish(self, record):
        payload = json.dumps(record)
        what = f"switch {record['switch']} port {record['port']}: link {record['link']}"
        # not under the lock: paho's thread can be in a callback that wants it. From here on nothing may raise
        # (the change would be published again), except for a message paho did not take
        info = self.client.publish(self.topic, payload, qos=1)
        if info.rc == mqtt.MQTT_ERR_QUEUE_SIZE:
            raise RuntimeError(f"MQTT publish refused: {mqtt.error_string(info.rc)}")
        with self.lock:
            if info.mid in self.early:
                self.early.discard(info.mid)
            else:
                self.unconfirmed.add(info.mid)
            waiting = self.waiting()
        # rc NO_CONN: the message is queued in paho for the reconnect
        if info.rc == mqtt.MQTT_ERR_SUCCESS and self.client.is_connected():
            log.info("%s (sent to the broker)", what)
        else:
            odd = "" if info.rc in (mqtt.MQTT_ERR_SUCCESS, mqtt.MQTT_ERR_NO_CONN) else f"; {mqtt.error_string(info.rc)}"
            log.info("%s (queued, %d waiting for the broker%s)", what, waiting, odd)


class Command(BaseCommand):
    help = "Poll the switches' board ports; publish link changes and keep the DHCP leases honest"

    def handle(self, *args, **options):
        site = getattr(settings, "SWITCH_POLLER_SITE", "")
        if not site:
            raise CommandError("SWITCH_POLLER_SITE is not set")
        broker = settings.FLEET_MQTT
        for key in ("username", "password"):
            if not broker.get(key):
                raise CommandError(
                    f'FLEET_MQTT has no "{key}": the gateway writes the broker login (fpgas.online-infra, roles/site '
                    "and roles/mqtt_credentials, infra pull request 388); the broker drops an anonymous client's port "
                    "records (fpgas.online-site issue 258)"
                )
        specs = configured_specs()
        if not specs:
            raise CommandError("no per-port-VLAN switches configured (FPGAS_SWITCHES_CONFIG)")
        period = float(getattr(settings, "SWITCH_POLL_SECONDS", DEFAULT_PERIOD))
        clients = {s.index: NetsnmpCliClient(s.mgmt_host, switch_community(s), timeout=SNMP_TIMEOUT, retries=0)
                   for s in specs}
        # read once here so a host with a broken ports.conf stops at start; the poller reads it again for each check
        gateway.read_with_retry(gateway.PORTS_CONF, gateway.parse_ports_conf)
        topic = f"fpgas/{site}/gw/port"

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.username_pw_set(broker["username"], broker["password"])
        # connect in the background and keep reconnecting: a broker that is not up yet (a fresh gateway's converge
        # starts this before the broker exists) or restarts must not stop the polling; qos 1 messages wait in paho's
        # queue until it is back
        link = Broker(client, topic, broker["host"], broker["port"])
        client.connect_async(broker["host"], broker["port"])
        client.loop_start()

        poller = Poller(
            specs=specs,
            read=lambda spec: clients[spec.index].get(request_oids(spec)),
            port_table=lambda: gateway.read_with_retry(gateway.PORTS_CONF, gateway.parse_ports_conf),
            leases=gateway.read_leases,
            release=lambda spec, port, cause: release_port_lease(spec.index, port, cause),
            publish=link.publish,
            keepalive=lambda: notify("WATCHDOG=1"),
        )
        log.info("polling %d switches every %s s; topic %s", len(specs), period, topic)
        notify("READY=1")
        run(poller, period, broker=link, finish=finisher(specs))


def finisher(specs):
    """The poller's second job (snmp_switch.owed): switch on a board port that a power cycle left off because the
    process doing it died. Called after each poll; a failure is logged and the polling goes on. It speaks to the
    switches through clients with the poller's own short timeout and no retry, so that a switch that does not answer
    holds up a poll by seconds, not minutes; a port not switched on is tried again on the next poll."""
    from snmp_switch.views import tell_board_page  # the board pages' channel layer, as the views tell them

    refs = [PortRef(spec.index, port, spec) for spec in specs for port in board_ports(spec)]

    def finish():
        try:
            owed.finish(refs, open_port_briefly, tell_board_page, keepalive=lambda: notify("WATCHDOG=1"))
            owed.stamp_poller(refs)  # only a poll whose owed ons were checked: owed.poller_alive() reads it
        except Exception:
            log.exception("the owed ons of power cycles could not be checked; tried again next poll")
    return finish


def open_port_briefly(ref):
    """`ref`'s port (a per-port-VLAN switch's), read and written with SNMP_TIMEOUT and no retry."""
    client = NetsnmpCliClient(ref.spec.mgmt_host, switch_community(ref.spec), timeout=SNMP_TIMEOUT, retries=0)
    return LibraryPort(library_switch(ref.spec, snmp_client=client, snmp_write_client=client), ref.port)


def run(poller, period, polls=None, sleep=time.sleep, clock=time.monotonic, broker=None, finish=None):
    """Poll every `period` seconds (forever, or `polls` times): WATCHDOG=1 after each complete poll, and a summary
    line every SUMMARY_POLLS (a poll that read nothing still counts: the journal says so, see snmp_switch.poller; the
    broker's outage is repeated from here through ``broker.tick``). ``finish``, when given, is called after each poll:
    it switches on the ports that power cycles left off (finisher()). An exception from a poll ends the process:
    systemd restarts it (Restart=always)."""
    done = 0
    while polls is None or done < polls:
        started = clock()
        poller.poll_once()
        if finish is not None:
            finish()
        notify("WATCHDOG=1")
        if broker is not None:
            broker.tick()
        done += 1
        if poller.polls % SUMMARY_POLLS == 0:
            log.info("%d polls: %s", poller.polls, poller.totals)
        sleep(max(0.0, period - (clock() - started)))
