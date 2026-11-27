"""Read switch state, diff against desired, optionally apply."""

from netgear_switch import SyncSwitch

from .plan import Action, SwitchSpec, desired_state, diff, foreign_memberships


class NotConverged(RuntimeError):
    """The switch, read back after an apply, still differs from the plan."""

    def __init__(self, remaining: list[Action],
                 foreign: dict[int, list[int]]):
        self.remaining = remaining
        self.foreign = foreign
        lines = [f"switch not converged after apply: "
                 f"{len(remaining)} action(s) still pending"]
        lines += [f"  board port {port} is still a member of VLAN(s) "
                  f"{', '.join(map(str, vids))} besides its own"
                  for port, vids in sorted(foreign.items())]
        super().__init__("\n".join(lines))


def converge(sw: SyncSwitch, specs: list[SwitchSpec], index: int,
             *, apply: bool) -> list[Action]:
    desired = desired_state(specs, index)
    actions = diff(sw.get_vlans(), dict(sw.get_pvids()), desired)
    if not apply:
        return actions
    for act in actions:
        match act:
            case ("create_vlan", vid, name):
                sw.create_vlan(vid, name)
            case ("membership", vid, port, mode):
                sw.set_vlan_membership(vid, port, mode, force=True)
            case ("pvid", port, vid):
                sw.set_pvid(port, vid, force=True)
            case ("delete_vlan", vid):
                sw.delete_vlan(vid, force=True)
    # Read the switch back: a write the switch accepted but did not act on
    # must fail here, not report a clean converge (fpgas.online-poe #16).
    if actions:
        after = sw.get_vlans()
        remaining = diff(after, dict(sw.get_pvids()), desired)
        if remaining:
            raise NotConverged(remaining, foreign_memberships(after, desired))
    return actions
