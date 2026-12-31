"""fpgas-switch-setup: converge Netgear switch VLAN config for fpgas.online.

Check mode (default) prints the pending actions and exits 2 if there are
any; --apply executes them, printing each once it is done, reads the switch
back, and exits 3 if it is not as planned. VLANs are created and deleted only in
2101-2348; board ports are also removed from every VLAN but their own,
whatever its ID (see plan.diff).
"""

import argparse
import os
import sys

import yaml
from netgear_switch import SyncSwitch, get_model
from netgear_switch.errors import NetgearSwitchError
from netgear_switch.transport.sync.snmp_netsnmp_cli import NetsnmpCliClient

from .apply import ApplyError, converge
from .plan import OWN_RANGE, SwitchSpec, vlan_id

MAX_VLAN = 4094


class SwitchesFileError(ValueError):
    """The switches file cannot be read, or does not describe the switches."""


def _int(entry: dict, key: str, low: int, high: int) -> int:
    value = entry.get(key)
    if type(value) is not int or not low <= value <= high:  # a bool is no number
        raise SwitchesFileError(f"{key} must be a whole number from {low} to "
                                f"{high}, not {value!r}")
    return value


def _text(entry: dict, key: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value:
        raise SwitchesFileError(f"{key} must be a text, not {value!r}")
    return value


def _spec(entry) -> SwitchSpec:
    """One entry of the file. A number in quotes is refused, not converted: the
    trunk ports are compared with port numbers, and "47" would match none. Keys
    that are not known are passed over (infra's template may be newer)."""
    if not isinstance(entry, dict):
        raise SwitchesFileError(f"must be a mapping, not {entry!r}")
    model = _text(entry, "model")
    try:
        ports = get_model(model).port_count
    except NetgearSwitchError as exc:
        raise SwitchesFileError(f"model: {exc}") from exc
    downstream = entry.get("downstream_trunk_ports")
    if not isinstance(downstream, list):
        raise SwitchesFileError(f"downstream_trunk_ports must be a list, not {downstream!r}")
    spec = SwitchSpec(
        index=_int(entry, "index", 1, 99), model=model,
        mgmt_host=_text(entry, "mgmt_host"),
        access_ports=_int(entry, "access_ports", 1, ports),
        gateway_trunk_port=_int(entry, "gateway_trunk_port", 1, ports),
        downstream_trunk_ports=tuple(
            _int({"downstream_trunk_ports": port}, "downstream_trunk_ports", 1, ports)
            for port in downstream),
        house_uplink_port=_int(entry, "house_uplink_port", 1, ports),
        management_vlan=(None if entry.get("management_vlan") is None
                         else _int(entry, "management_vlan", 1, MAX_VLAN)),
    )
    jobs: dict[int, str] = {}
    for job, port in [("gateway_trunk_port", spec.gateway_trunk_port),
                      ("house_uplink_port", spec.house_uplink_port),
                      *[("downstream_trunk_ports", p) for p in spec.downstream_trunk_ports]]:
        # A port that is a trunk and the uplink, or two trunks, is a mistake in the file: the plan would give the
        # uplink a trunk's tagged VLANs. A trunk inside the access range is plan.desired_state's refusal.
        if port in jobs:
            raise SwitchesFileError(f"index {spec.index}: port {port} is " + (
                f"named twice in {job}" if jobs[port] == job else f"both {jobs[port]} and {job}"))
        jobs[port] = job
    last = vlan_id(spec.index, spec.access_ports)
    if last not in OWN_RANGE:
        raise SwitchesFileError(f"index and access_ports give VLAN {last}, outside "
                                f"{OWN_RANGE[0]}-{OWN_RANGE[-1]}")
    return spec


def load_specs(path: str) -> list[SwitchSpec]:
    """The switches in the file, checked; SwitchesFileError names what is wrong."""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise SwitchesFileError(f"{path}: cannot be read: {exc}") from exc
    entries = data.get("switches") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise SwitchesFileError(f"{path}: no list of switches under `switches:`")
    specs: list[SwitchSpec] = []
    for n, entry in enumerate(entries, 1):
        try:
            spec = _spec(entry)
            if any(s.index == spec.index for s in specs):
                raise SwitchesFileError(f"index {spec.index} is there twice")
        except SwitchesFileError as exc:
            raise SwitchesFileError(f"{path}: switch entry {n}: {exc}") from exc
        specs.append(spec)
    return specs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--switch", type=int, required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--host", help="override mgmt_host from config")
    ap.add_argument("--community",
                    default=os.environ.get("FPGAS_SWITCH_COMMUNITY"))
    args = ap.parse_args()
    if not args.community:
        print("no SNMP community (--community or FPGAS_SWITCH_COMMUNITY)",
              file=sys.stderr)
        return 1
    try:
        specs = load_specs(args.config)
    except SwitchesFileError as exc:
        print(exc, file=sys.stderr)
        return 1
    spec = next((s for s in specs if s.index == args.switch), None)
    if spec is None:
        print(f"switch {args.switch} is not in {args.config}", file=sys.stderr)
        return 1
    # Both read AND write communities are required: SyncSwitch raises
    # CredentialError on any write op if snmp_write_community is unset, even
    # when snmp_community (read) is present. This deployment uses a single
    # community string for both read and write per-switch, so pass it twice.
    host = args.host or spec.mgmt_host
    sw = SyncSwitch(get_model(spec.model), host,
                    snmp_community=args.community,
                    snmp_write_community=args.community)

    def show(act):
        print(" ".join(str(a) for a in act), flush=True)

    try:
        actions = converge(sw, specs, args.switch, apply=args.apply, report=show,
                           client=NetsnmpCliClient(host, args.community))
    except ApplyError as exc:
        print(exc, file=sys.stderr)
        return 3
    except (NetgearSwitchError, ValueError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if not args.apply:
        for act in actions:
            show(act)
    if actions and not args.apply:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
