"""The gateway's own files the switch poller reads: dnsmasq's per-port ranges and its lease file. Read-only.

``/etc/dnsmasq.d/ports.conf`` (rendered by fpgas.online-infra's ``pxe`` role) gives each per-port interface
``v<vlan>`` its one IPv4 and one IPv6 address and the lease time. The lease file is dnsmasq's
``/var/lib/misc/dnsmasq.leases``. Its content comes partly from clients (host names, client ids), and dnsmasq
rewrites it in place, so a reader can catch it half written. ports.conf is ours and is parsed strictly; from the
lease file only each lease's address and expiry are taken, and a line that is not a lease is passed over.
"""

import ipaddress
import re
import time

from snmp_switch.poller import Lease

PORTS_CONF = "/etc/dnsmasq.d/ports.conf"
LEASE_FILE = "/var/lib/misc/dnsmasq.leases"

_IFACE = re.compile(r"v([0-9]{4})")
# a line is a per-port range when its tag is v and a digit: from there on it must have exactly the shape the pxe
# role renders, or the file is refused (a line passed over would leave that port's leases unreconciled)
_PER_PORT = re.compile(r"dhcp-range=tag:v[0-9]")
_RANGE = re.compile(r"dhcp-range=tag:(v[0-9]{4}),([^,\s]+),([^,\s]+),(.*)")
_LEASE_TIME = re.compile(r"([0-9]+)([smhd]?)")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}

READ_TRIES = 3
READ_PAUSE = 0.2


class GatewayFileError(Exception):
    """A gateway file is not in the shape this module knows."""


def port_of_vlan(vlan):
    """(switch, port) for a per-port VLAN id: the inverse of switch_setup.plan.vlan_id."""
    s, p = divmod(vlan - 2000, 100)
    if s < 1 or p < 1:
        raise GatewayFileError(f"VLAN {vlan} is not a per-port VLAN")
    return s, p


def _seconds(text):
    m = _LEASE_TIME.fullmatch(text.strip())
    if not m:
        raise GatewayFileError(f"lease time {text!r} not understood")
    return int(m[1]) * _UNITS[m[2]]


def _per_port_range(line):
    """(iface, address, lease seconds) of one per-port range line, in the shape ports.conf.j2 renders:
    ``dhcp-range=tag:v<vlan>,<ip>,<ip>,<netmask>,<time>`` for IPv4, ``...,<ip6>,<ip6>,off-link,<prefix>,<time>``
    for IPv6."""
    m = _RANGE.fullmatch(line)
    if not m:
        raise GatewayFileError("not dhcp-range=tag:v<vlan>,<address>,<address>,<options>")
    iface, start, end, rest = m.groups()
    if start != end:
        raise GatewayFileError(f"a per-port range must be one address, not {start}-{end}")
    ip = ipaddress.ip_address(start)
    options = rest.split(",")
    if ip.version == 4:
        shape = len(options) == 2
        if shape:
            ipaddress.IPv4Address(options[0])  # the netmask
    else:
        shape = len(options) == 3 and options[0] == "off-link" and options[1].isdigit()
    if not shape:
        raise GatewayFileError("the options are not <netmask>,<time> (IPv4) or off-link,<prefix>,<time> (IPv6)")
    port_of_vlan(int(_IFACE.fullmatch(iface)[1]))
    return iface, ip, _seconds(options[-1])


def parse_ports_conf(text):
    """({(switch, port): {address, ...}}, lease seconds) from ports.conf's per-port dhcp-range lines.

    Strict: a line that starts like a per-port range (``dhcp-range=tag:v`` and a digit) but is not in the shape
    the pxe role renders is a GatewayFileError naming it. Every per-port range must have the same lease time (the
    poller's lease-age guard depends on one value)."""
    addresses = {}
    times = set()
    for line in text.splitlines():
        line = line.strip()
        if not _PER_PORT.match(line):
            continue
        try:
            iface, ip, seconds = _per_port_range(line)
        except (GatewayFileError, ValueError) as exc:  # ValueError: an address that is not one
            raise GatewayFileError(f'ports.conf line "{line}": {exc}') from None
        addresses.setdefault(port_of_vlan(int(_IFACE.fullmatch(iface)[1])), set()).add(str(ip))
        times.add(seconds)
    if not addresses:
        raise GatewayFileError("no per-port dhcp-range lines")
    if len(times) != 1:
        raise GatewayFileError(f"per-port lease times differ: {sorted(times)}")
    return addresses, times.pop()


def parse_leases(text):
    """[Lease] from dnsmasq's lease file, from every line that is a lease: v4 `expiry mac address hostname
    client-id`, v6 `expiry [T]iaid address hostname client-duid`. Only the expiry and the address are used, and any
    other line (the `duid` line, a line caught half written) is passed over: a lease missed this way only waits for
    the next poll, and nothing read from the file reaches a command."""
    leases = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 3 or not fields[0].isdigit():
            continue
        try:
            address = ipaddress.ip_address(fields[2])
        except ValueError:
            continue
        leases.append(Lease(str(address), int(fields[0])))
    return leases


def read_leases(path=LEASE_FILE, sleep=time.sleep):
    """parse_leases of a read that two consecutive reads agree on (dnsmasq truncates the file and writes it again),
    or GatewayFileError after READ_TRIES reads."""
    previous = None
    for _ in range(READ_TRIES * 2):
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if text == previous:
            return parse_leases(text)
        previous = text
        sleep(READ_PAUSE)
    raise GatewayFileError(f"{path} did not read the same twice")


def read_with_retry(path, parse, tries=READ_TRIES, pause=READ_PAUSE):
    """parse(text of path), retried when the file was caught mid-rewrite; the last error is raised."""
    for attempt in range(tries):
        try:
            with open(path, encoding="utf-8") as f:
                return parse(f.read())
        except (GatewayFileError, UnicodeDecodeError):
            if attempt == tries - 1:
                raise
            time.sleep(pause)
    raise AssertionError("unreachable")
