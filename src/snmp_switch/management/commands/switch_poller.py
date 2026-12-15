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

import json
import logging
import os
import signal
import socket
import time

import paho.mqtt.client as mqtt
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from netgear_switch.transport.sync.snmp_netsnmp_cli import NetsnmpCliClient

from snmp_switch import gateway
from snmp_switch.poller import Poller, request_oids
from snmp_switch.release import release_port_lease
from snmp_switch.switches import configured_specs, switch_community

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


def on_connect(client, userdata, flags, reason_code, properties):
    """A refused login does not get better by trying again: say so and stop, rather than poll on with every record
    waiting in a queue that will never drain."""
    if reason_code.is_failure:
        log.critical("the broker refused the switch poller: %s", reason_code)
        stop_process()
    else:
        log.info("connected to the broker")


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
        client.on_connect = on_connect
        # connect in the background and keep reconnecting: a broker that is not up yet (a fresh gateway's converge
        # starts this before the broker exists) or restarts must not stop the polling; qos 1 messages wait in paho's
        # queue until it is back
        client.connect_async(broker["host"], broker["port"])
        client.loop_start()

        def publish(record):
            client.publish(topic, json.dumps(record), qos=1)
            log.info("switch %(switch)s port %(port)s: link %(link)s", record)

        poller = Poller(
            specs=specs,
            read=lambda spec: clients[spec.index].get(request_oids(spec)),
            port_table=lambda: gateway.read_with_retry(gateway.PORTS_CONF, gateway.parse_ports_conf),
            leases=gateway.read_leases,
            release=lambda spec, port, cause: release_port_lease(spec.index, port, cause),
            publish=publish,
            keepalive=lambda: notify("WATCHDOG=1"),
        )
        log.info("polling %d switches every %s s; topic %s", len(specs), period, topic)
        notify("READY=1")
        run(poller, period)


def run(poller, period, polls=None, sleep=time.sleep, clock=time.monotonic):
    """Poll every `period` seconds (forever, or `polls` times): WATCHDOG=1 after each complete poll, and a summary
    line every SUMMARY_POLLS. An exception from a poll ends the process: systemd restarts it (Restart=always)."""
    done = 0
    while polls is None or done < polls:
        started = clock()
        poller.poll_once()
        notify("WATCHDOG=1")
        done += 1
        if poller.polls % SUMMARY_POLLS == 0:
            log.info("%d polls: %s", poller.polls, poller.totals)
        sleep(max(0.0, period - (clock() - started)))
