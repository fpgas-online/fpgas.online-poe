"""A switch in memory, for the watchdog's tests that need no SNMP."""

from types import SimpleNamespace

from netgear_switch import PoEDetect

from fleet_watchdog.service import Watchdog
from fleet_watchdog.switches import PortSnapshot


class FakeSwitch:
    """`detect` is what each port shows while it is switched on."""

    def __init__(self, detect):
        self.detect = dict(detect)
        self.off = set()
        self.log = []
        self.deaf = False  # takes no writes

    def set_poe(self, port, on):
        if self.deaf:
            raise OSError("the switch does not answer")
        self.log.append((port, on))
        (self.off.discard if on else self.off.add)(port)

    def get_poe(self):
        return [
            SimpleNamespace(
                port=port, admin_enabled=port not in self.off,
                detect=PoEDetect.DISABLED if port in self.off else detect,
            )
            for port, detect in self.detect.items()
        ]


class FakeSwitchWatchdog(Watchdog):
    """The service, over FakeSwitches by index. `boards` are its ports."""

    def __init__(self, cfg, switches, boards, **kwargs):
        self.fake = switches
        self.boards = boards
        super().__init__(cfg, **kwargs)

    def switch(self, index):
        return self.fake[index]

    def scan(self):
        snapshots = []
        for board in self.boards:
            port = next(p for p in self.fake[board.switch].get_poe() if p.port == board.port)
            if board.port not in self.cfg.exclude.get(board.switch, ()):
                snapshots.append(PortSnapshot(
                    board=board, detect=port.detect, admin_enabled=port.admin_enabled,
                    link_enabled=True, power_mw=None,
                ))
        return snapshots, 0
