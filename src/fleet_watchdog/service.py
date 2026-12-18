"""The sweep loop: scan, recover, probe, decide, act, log.

Reporting is the journal and nothing else, by design. What has to survive a
restart is in one small file (memory.py): which ports hold a board of ours, how
many power cycles each has used up, and which ports this service has switched
off. The rest is found again in the next sweeps. The first sweep after any start
restarts no board.

That matters because this process is meant to exit when the world stops making
sense, rather than logging into the void forever. systemd restarts it; if the
condition persists, StartLimitBurst puts the unit in `failed`, which is the
only signal anything outside the journal can actually read.
"""

from __future__ import annotations

import dataclasses
import logging
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from netgear_switch import PoEDetect
from netgear_switch.snmp_write import PoeCycleTimeouts

from switch_setup.cli import load_specs

from . import memory
from . import ping as ping_mod
from .config import WatchdogConfig
from .cycle import clear_fault, cycle_port
from .policy import (
    BoardState,
    Camera,
    Decision,
    LinkDecision,
    Observation,
    Reason,
    boards_without_power,
    decide,
    decide_link,
    link_dead,
    ports_to_recover,
    seen_up_lately,
)
from .probe import SshProbe, probe_all
from .root import Root, RootUnusable, read_root
from .switches import Board, PortSnapshot, community_for, open_switch, scan_ports

log = logging.getLogger("fleet_watchdog")

#: How many boards to name before truncating a summary line.
_NAME_LIMIT = 12


def _summarise(boards: list[Board]) -> str:
    names = [f"sw{b.switch}/p{b.port}" for b in sorted(boards, key=lambda b: (b.switch, b.port))]
    if len(names) <= _NAME_LIMIT:
        return ", ".join(names)
    return f"{', '.join(names[:_NAME_LIMIT])} and {len(names) - _NAME_LIMIT} more"


def _still_so(obs: Observation, reason: Reason) -> bool:
    if reason is Reason.CAMERA:
        return obs.ok and obs.camera is Camera.NO_VIDEO
    return not (obs.login_worked or obs.refused or obs.internal or obs.foreign)


class Watchdog:
    def __init__(
        self,
        cfg: WatchdogConfig,
        probe: Callable[[Board], Observation] | None = None,
        sleep: Callable[[float], object] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        poe_timeouts: PoeCycleTimeouts | None = None,
        ping: Callable[[str], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.probe = probe or SshProbe(cfg)
        # The narrow mode's only look at a board (cfg.mode "link"): True if something answers at its address.
        self.ping = ping or ping_mod.answers
        self.clock = clock
        self.wall = wall
        # Set on SIGTERM and SIGINT. The flag is what decisions look at; the
        # event is what ends a wait.
        self._shutdown = False
        self._stop = threading.Event()
        # While a port is off nothing ends the wait, so `sleep` is for that
        # alone. Every other wait is `wait`, which a stop ends at once.
        self.sleep = sleep or time.sleep
        self.wait = sleep or self._stop.wait
        self.states: dict[Board, BoardState] = memory.load(cfg.state_dir, cfg.pib_network)
        self._remembered: str | None = None
        self.first_sweep = True
        # The narrow mode cuts nothing until boot_grace has passed since this start: a cut made before a restart is
        # not in the memory, and a board cut just then must not be cut again inside its grace.
        self.started_at = self.clock()
        self._switches: dict[int, object] = {}
        # Deadlines for the switch to show a port off, and on again. The
        # defaults are right for real hardware; tests inject tiny ones.
        self.poe_timeouts = poe_timeouts or PoeCycleTimeouts()
        # run_cycles fans cycle() out across threads, and two boards on the
        # same switch in one sweep is the common case. Without this lock, two
        # threads can both pass the "not cached yet" check before either
        # assigns, each building its own SyncSwitch; one handle is then
        # silently discarded and its connection leaked. Held across
        # open_switch deliberately: handle creation is already effectively
        # serial, and the lock is uncontended once a handle exists.
        self._switch_lock = threading.Lock()
        # The threads of a sweep write the memory as well: see note().
        self._memory_lock = threading.RLock()

    # -- switch access ----------------------------------------------------

    def specs(self):
        return load_specs(self.cfg.switches_config)

    def switch(self, index: int):
        with self._switch_lock:
            if index not in self._switches:
                spec = next((s for s in self.specs() if s.index == index), None)
                if spec is None:
                    raise KeyError(f"switch {index} is not in {self.cfg.switches_config}")
                self._switches[index] = open_switch(spec, community_for(index))
            return self._switches[index]

    def scan(self) -> tuple[list[PortSnapshot], int]:
        """Every watchable access port on every switch, with its PoE state.

        A switch that cannot be read costs its ports from this sweep and says
        so every time. It is deliberately NOT fatal on its own: exiting would
        stop watching the switches that ARE answering, and a restart cannot
        fix an unreachable switch. When no switch answers at all the sweep
        finds nothing, and that IS fatal -- see decide().

        self.specs() is outside the guard on purpose: an unreadable switch
        list is structural, and run() turns that into an exit.
        """
        snapshots: list[PortSnapshot] = []
        failures = 0
        for spec in self.specs():
            try:
                sw = self.switch(spec.index)
                snapshots.extend(
                    scan_ports(
                        sw,
                        spec,
                        self.cfg.exclude.get(spec.index, frozenset()),
                        self.cfg.pib_network,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - one switch must not end the sweep
                failures += 1
                log.error("switch %s unreadable, skipping its ports: %s", spec.index, exc)
        return snapshots, failures

    # -- the memory -------------------------------------------------------

    def remember(self) -> None:
        """Write the memory if it changed. A failure ends the sweep: without
        its memory this service could restart a board without limit."""
        with self._memory_lock:
            text = memory.render(self.states)
            if text != self._remembered:
                memory.save(self.cfg.state_dir, text)
                self._remembered = text

    def note(self, board: Board, *, switched_off: bool, count: str | None = None) -> None:
        """Write down that a port is off, or on again, and one more attempt."""
        with self._memory_lock:
            state = self.states.setdefault(board, BoardState())
            state.switched_off = switched_off
            if count:
                setattr(state, count, getattr(state, count) + 1)
            self.remember()

    # -- switching ports on and off ---------------------------------------

    def switch_on(self, board: Board) -> bool:
        """Switch on a port that this service switched off, and forget that it
        did once the switch reads it back. It stays written down otherwise."""
        error: Exception | None = None
        for attempt in range(3):
            if attempt:
                self.sleep(2)
            try:
                self.switch(board.switch).set_poe(board.port, True)
            except Exception as exc:  # noqa: BLE001 - whatever it was, try again
                error = exc
                continue
            self.note(board, switched_off=False)
            return True
        log.error(
            "%s COULD NOT RESTORE POWER (%s). This service switched it off, and "
            "tries again at every sweep and at its next start.", board, error,
        )
        return False

    def switch_on_what_was_left_off(self, dry_run: bool) -> None:
        """Before anything else, whatever else is wrong: a port this service
        switched off is never left off. Also one that is excluded by now.

        One that is on has been seen on again, and the record is struck out:
        kept, it would undo the next "off" by a person."""
        for board in [b for b, state in self.states.items() if state.switched_off]:
            if self.is_on(board):
                if not dry_run:
                    self.note(board, switched_off=False)
            elif dry_run:
                log.warning("%s was left off by this service; would switch it on", board)
            elif self.switch_on(board):
                self.states[board].last_cycle = self.clock()
                log.warning("%s was left off by this service; switched it on", board)

    def is_on(self, board: Board) -> bool:
        try:
            rows = self.switch(board.switch).get_poe()
        except Exception as exc:  # noqa: BLE001 - not known is not on
            log.error("%s cannot be read: %s", board, exc)
            return False
        return any(p.port == board.port and p.admin_enabled for p in rows)

    def read_root(self) -> Root:
        return read_root(self.cfg.nfs_root, self.wall(), self.cfg.root_update_hold)

    def why_not(self, board: Board, reason: Reason | None) -> str | None:
        """The last look before the power is cut: a reason to leave it, or None.

        The sweep that decided it can be minutes old. Since then the board may
        have come back, somebody may have switched its port off, or an update
        of the root may have begun. `reason` is None for a PoE fault.

        The port comes last: a silent board takes half a minute to ask, and a
        person can switch the port off meanwhile.
        """
        if reason is Reason.NO_LINK:
            return self.why_not_link(board)
        if reason is not None:
            seen = probe_all(self.probe, [board], 1, lambda: self._shutdown, self.wall)
            if seen and not _still_so(seen[0], reason):
                return "it is not so any more"
        hold = self.read_root().hold
        if hold:
            return hold
        port = next((p for p in self.switch(board.switch).get_poe() if p.port == board.port), None)
        if port is None:
            return "the switch does not list the port"
        if not port.admin_enabled:
            return "somebody switched the port off"
        if reason is None:
            if port.detect is not PoEDetect.FAULT:
                return "the PoE fault is gone"
        elif port.detect is not PoEDetect.DELIVERING:
            return f"the port gives no power any more ({port.detect.value})"
        if self._shutdown:
            return "this service was asked to stop"
        return None

    def why_not_link(self, board: Board) -> str | None:
        """The narrow mode's last look: every condition of policy.decide_link once more, the port read last."""
        try:
            if self.ping(board.ip):
                return "something answers a ping at its address now"
        except ping_mod.PingError as exc:
            return f"the ping could not be sent ({exc})"
        hold = self.read_root().hold
        if hold:
            return hold
        sw = self.switch(board.switch)
        poe = next((p for p in sw.get_poe() if p.port == board.port), None)
        link = next((p for p in sw.get_ports() if p.port == board.port), None)
        if poe is None or link is None:
            return "the switch does not list the port"
        if not poe.admin_enabled:
            return "somebody switched the port off"
        if not link.admin_enabled:
            return "somebody switched the port's link off"
        if poe.detect is not PoEDetect.DELIVERING:
            return f"the port gives no power any more ({poe.detect.value})"
        if link.oper_status != 2:
            return f"the switch does not report its link down now (ifOperStatus {link.oper_status})"
        if self._shutdown:
            return "this service was asked to stop"
        return None

    def may_cut(self, board: Board, reason: Reason | None) -> bool:
        try:
            why = self.why_not(board, reason)
        except Exception as exc:  # noqa: BLE001 - not known is no
            why = f"the last look at it failed: {exc}"
        if why:
            log.warning("%s left alone: %s", board, why)
        return why is None

    def recover(self, snapshots: list[PortSnapshot], hold: str | None = None, dry_run: bool = False) -> int:
        """Clear PoE faults, and report the ports that are not in service.

        Runs before probing: a port that is not delivering has no board to
        probe. A port recovered here is not probed until the next sweep, which
        is also about how long a board takes to boot.

        Ports switched off by anyone else are reported and left alone -- see
        policy.ports_to_recover. Returns how many power cycles it made.
        """
        faulted, attention, left_alone = ports_to_recover(
            snapshots, self.states, self.cfg, self.clock()
        )
        for board, why in attention:
            log.error("%s %s", board, why)
        for board, why in left_alone:
            log.warning("%s %s", board, why)
        room = 0 if hold else max(0, self.cfg.max_cycles_per_sweep)
        for board in faulted[room:]:
            log.warning("%s PoE fault; not cleared in this sweep: %s", board, hold or "enough power cycles for one")
        now = faulted[:room]
        if dry_run:
            for board in now:
                log.warning("%s would clear its PoE fault", board)
            return len(now)
        if not now:
            return 0
        with ThreadPoolExecutor(max(1, min(self.cfg.cycle_concurrency, len(now)))) as pool:
            return sum(pool.map(self.clear_one, now))

    def clear_one(self, board: Board) -> bool:
        """Clear one PoE fault. True if the port was switched off for it."""
        if not self.may_cut(board, None):
            return False
        # Written down BEFORE the port goes off: see cycle().
        self.note(board, switched_off=True, count="recovery_attempts")
        state = self.states[board]
        log.warning(
            "%s clearing its PoE fault, attempt %d of %d",
            board, state.recovery_attempts, self.cfg.max_recovery_attempts,
        )
        try:
            clear_fault(self.switch(board.switch), board.port, **self._waits(board))
            log.warning("%s PoE fault cleared: port back in service", board)
        except Exception as exc:  # noqa: BLE001 - one port must not end the sweep
            log.error("%s clearing its PoE fault failed: %s", board, exc)
        finally:
            # Whether or not it worked, the port is on again, and has the boot
            # grace before anything else touches it. No second "on" after the
            # first: a person may have switched the port off since.
            state.last_cycle = self.clock()
            if state.switched_off:
                self.switch_on(board)
        return True

    def _waits(self, board: Board) -> dict:
        return {
            "on_again": lambda: self.note(board, switched_off=False),
            "sleep": self.sleep,
            "wait": self.wait,
            "stopping": lambda: self._shutdown,
            "off_timeout": self.poe_timeouts.off_timeout,
            "on_timeout": self.poe_timeouts.on_timeout,
            "poll": self.poe_timeouts.poll_interval,
        }

    # -- one sweep --------------------------------------------------------

    def sweep(self, dry_run: bool = False) -> Decision:
        """Look at every port, decide, and act. A dry run writes nothing,
        neither to a switch nor to the memory."""
        if self.cfg.mode == "link":
            return self.sweep_link(dry_run)
        self.switch_on_what_was_left_off(dry_run)
        if not dry_run:
            # The first time this always writes, so a directory that cannot be
            # written stops the service before it has cut anything.
            self.remember()
        root = self.read_root()
        snapshots, switch_errors = self.scan()
        spent = self.recover(snapshots, hold=root.hold, dry_run=dry_run)

        boards = [s.board for s in snapshots if s.delivering and not s.link_switched_off]
        observations = probe_all(
            self.probe, boards, self.cfg.probe_concurrency, lambda: self._shutdown, self.wall
        )
        if self._shutdown:
            # The stop may have ended the logins too. What they say is worth nothing.
            return Decision()
        # Read again: the probes take minutes, and an update may have begun.
        decision = decide(
            observations, self.states, self.cfg, self.clock(), self.first_sweep,
            root=self.read_root(), spent=spent,
        )
        self.first_sweep = False

        if decision.unhealthy and switch_errors:
            decision = dataclasses.replace(
                decision,
                unhealthy=f"{decision.unhealthy} ({switch_errors} switch(es) unreadable)",
            )

        self.log_sweep(decision, observations, snapshots)
        if not dry_run:
            self.remember()
            self.run_cycles(decision)
        return decision

    def sweep_link(self, dry_run: bool = False) -> Decision:
        """One sweep of the narrow mode (policy.decide_link). It logs in nowhere, clears no PoE fault, and cuts only a
        port that draws power with no link and answers no ping, two sweeps in a row."""
        self.switch_on_what_was_left_off(dry_run)
        if not dry_run:
            self.remember()
        snapshots, switch_errors = self.scan()
        wall = self.wall()
        answers: dict[Board, bool | str] = {}
        for snap in snapshots:
            if link_dead(snap) and seen_up_lately(self.states.get(snap.board, BoardState()), self.cfg, wall):
                try:
                    answers[snap.board] = self.ping(snap.board.ip)
                except ping_mod.PingError as exc:
                    answers[snap.board] = str(exc)
        if self._shutdown:
            return Decision()
        seen = decide_link(
            snapshots, answers, self.states, self.cfg, self.clock(),
            self.first_sweep or self.clock() - self.started_at < self.cfg.boot_grace, root=self.read_root(),
            wall=wall,
        )
        self.first_sweep = False
        unhealthy = seen.unhealthy
        if unhealthy and switch_errors:
            unhealthy = f"{unhealthy} ({switch_errors} switch(es) unreadable)"
        self.log_link_sweep(seen, snapshots)
        decision = Decision(
            cycles=seen.cycles, waiting=seen.waiting, attention=seen.attention, hold=seen.hold,
            hold_alarm=seen.hold_alarm, breaker_tripped=seen.breaker_tripped, unhealthy=unhealthy,
            occupied=seen.delivering,
        )
        if dry_run:
            for board, reason in decision.cycles:
                log.warning("%s would cycle PoE: %s", board, reason.value)
        else:
            self.remember()
            self.run_cycles(decision)
        return decision

    def log_link_sweep(self, seen: LinkDecision, snapshots: list[PortSnapshot]) -> None:
        """Every sweep: one summary line, and each port that meets the conditions, by name."""
        no_link = sum(1 for s in snapshots if s.delivering and s.link_up is False)
        log.info(
            "sweep (link): ports=%d delivering=%d no_link=%d dead=%d not_seen_up=%d unknown=%d cycling=%d waiting=%d%s%s",
            len(snapshots), seen.delivering, no_link, len(seen.dead), len(seen.stale), len(seen.unknown),
            len(seen.cycles),
            len(seen.waiting), " HOLD" if seen.hold else "", " BREAKER" if seen.breaker_tripped else "",
        )
        for board, sweeps in seen.dead:
            log.warning(
                "%s draws power, has no link and answers no ping (%d sweep(s) in a row, cycles at %d)",
                board, sweeps, self.cfg.fail_threshold,
            )
        for board, why in seen.unknown:
            log.warning("%s %s", board, why)
        for board, when in seen.stale:
            log.info(
                "%s draws power with no link, but its link was last seen up %s, not within %.0f h: left to a person",
                board, when, self.cfg.link_seen_window / 3600,
            )
        if seen.hold:
            log.log(logging.ERROR if seen.hold_alarm else logging.WARNING, "restarting nothing: %s", seen.hold)
        if seen.breaker_tripped:
            log.error(
                "breaker: %d of %d powered ports have no link at once; cycling nothing. Suspect the switch or its "
                "power, not the boards.", len(seen.dead), seen.delivering,
            )
        for board, why in seen.attention:
            log.error("%s %s", board, why)
        for board, reason in seen.waiting:
            log.warning(
                "%s waits for a later sweep (%s): %d power cycles are enough for one",
                board, reason.value, self.cfg.max_cycles_per_sweep,
            )

    def log_sweep(
        self,
        decision: Decision,
        observations: list[Observation],
        snapshots: list[PortSnapshot],
    ) -> None:
        """Say what happened, every sweep.

        A failing board is named on EVERY sweep it fails, not just the first.
        Logging it once meant a board stuck failing for a week showed up as a
        bare `failed=1` with no name and no reason, and the whole point of the
        per-board prefix is that `journalctl | grep pi-sw2-p20` tells that
        board's story without the service being restarted in verbose mode.
        """
        strangers = {board for board, _ in decision.strangers}
        stale = {board for board, _ in decision.stale}
        held = {switch for switch, _ in decision.held_switches}
        for obs in observations:
            if obs.ok:
                log.debug(
                    "%s ok uptime=%s camera=%s",
                    obs.board,
                    f"{obs.uptime_s / 3600:.1f}h" if obs.uptime_s is not None else "-",
                    obs.camera.value if obs.camera else "-",
                )
                if obs.camera is Camera.NO_VIDEO and obs.board not in stale:
                    self.log_dark_camera(obs, decision)
            elif obs.internal:
                # probe_all already logged this one with its traceback; saying
                # it twice at two severities just buries the traceback.
                continue
            elif (
                obs.board in strangers or obs.board in stale or obs.board.switch in held
                or decision.breaker_tripped or decision.hold
            ):
                continue  # said below
            else:
                state = self.states.get(obs.board, BoardState())
                log.warning(
                    "%s probe failed (%d consecutive, cycles at %d): %s",
                    obs.board, state.consecutive_failures, self.cfg.fail_threshold,
                    obs.error,
                )

        faulted = [s.board for s in snapshots if s.faulted]
        off = [s.board for s in snapshots if s.powered_off]
        log.info(
            "sweep: ports=%d occupied=%d ours=%d ok=%d failed=%d stale=%d strangers=%d internal=%d "
            "cameras=%d no_video=%d "
            "faulted=%d off=%d cycling=%d waiting=%d%s%s",
            len(snapshots),
            decision.occupied,
            decision.ours,
            decision.ours - decision.failed - sum(1 for o in observations if o.board in stale and not o.ok),
            decision.failed,
            len(decision.stale),
            len(decision.strangers),
            decision.internal_errors,
            decision.cameras,
            len(decision.dark),
            len(faulted),
            len(off),
            len(decision.cycles),
            len(decision.waiting),
            " HOLD" if decision.hold else "",
            " BREAKER" if decision.breaker_tripped else "",
        )
        if decision.hold:
            log.log(
                logging.ERROR if decision.hold_alarm else logging.WARNING,
                "restarting nothing: %s", decision.hold,
            )
        for switch, what in decision.held_switches:
            log.error(
                "breaker for switch %d: %s; restarting none of them. Suspect the "
                "link to that switch or its network, not the boards.", switch, what,
            )
        for switch, what in decision.held_cameras:
            if not decision.camera_breaker:
                log.error("camera breaker for switch %d: %s; restarting no board there for its camera.", switch, what)
        if decision.breaker_tripped:
            log.error(
                "%s; cycling nothing. Suspect the watchdog, not the fleet: key, "
                "user, routing, switch or the NFS root host key.",
                decision.unhealthy,
            )
            # One line rather than one per board: under a breaker every board
            # is failing, and 35 warnings a sweep buries the breaker itself.
            failing = [o.board for o in observations if not o.ok and o.board not in strangers and o.board not in stale]
            if failing:
                log.error("circuit breaker: failing boards: %s", _summarise(failing))

        if decision.camera_breaker:
            log.error(
                "camera breaker: %d of %d cameras send no video; restarting no "
                "board for its camera. Suspect the stream server on the gateway, "
                "not the boards: %s",
                len(decision.dark), decision.cameras, _summarise(list(decision.dark)),
            )
        for board, why in decision.attention:
            log.error("%s %s", board, why)
        for board, reason in decision.waiting:
            log.warning(
                "%s waits for a later sweep (%s): %d power cycles are enough for one",
                board, reason.value, self.cfg.max_cycles_per_sweep,
            )
        if decision.stale and (decision.hold or decision.breaker_tripped):
            # Again one line, as it can be all of them; but with every name.
            log.warning(
                "%d board(s) run, but refuse our login or lost their camera: %s",
                len(stale), ", ".join(f"sw{b.switch}/p{b.port}" for b, _ in decision.stale),
            )
        else:
            for board, why in decision.stale:
                log.warning("%s %s", board, why)
        without_power = boards_without_power(snapshots, self.states)
        if without_power:
            log.warning("%d board(s) of ours without power:", len(without_power))
        for board, why in without_power:
            log.warning("%s gets no power from its port, the switch says: %s", board, why)
        if decision.strangers:
            log.warning("%d powered port(s) without a board of ours:", len(decision.strangers))
        for board, why in decision.strangers:
            log.warning("%s %s", board, why)

    def log_dark_camera(self, obs: Observation, decision: Decision) -> None:
        failures = self.states.get(obs.board, BoardState()).camera_failures
        if (
            decision.hold or decision.camera_breaker
            or obs.board.switch in {switch for switch, _ in decision.held_cameras}
            or obs.board in {board for board, _ in decision.attention}
        ):
            return  # said by the line of the hold or the breaker, or by the one that gives it up
        if obs.board in decision.dark:
            log.warning(
                "%s camera sends no video (%d consecutive, cycles at %d): %s",
                obs.board, failures, self.cfg.camera_fail_threshold, obs.camera_detail,
            )
        else:
            log.info(
                "%s camera sends no video yet, the board has just started: %s",
                obs.board, obs.camera_detail,
            )

    def run_cycles(self, decision: Decision) -> None:
        if not decision.cycles:
            return
        workers = max(1, min(self.cfg.cycle_concurrency, len(decision.cycles)))
        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(lambda item: self.cycle(*item), decision.cycles))

    def cycle(self, board: Board, reason: Reason) -> None:
        if not self.may_cut(board, reason):
            return
        log.warning("%s cycling PoE: %s", board, reason.value)
        # Written down BEFORE the port goes off, whether or not the cycle then
        # works. If this process dies between the off and the on, the next one
        # knows that the port was left off by this service, not by a person at
        # the board page, and that this cycle is used up. If it cannot be
        # written, this raises and the port stays on.
        self.note(
            board, switched_off=True,
            count="camera_cycles" if reason is Reason.CAMERA else "unanswered_cycles",
        )
        state = self.states[board]
        try:
            cycle_port(
                self.switch(board.switch), board.port, self.cfg.poe_off_seconds, **self._waits(board)
            )
            # Whatever runs on it now started just now, from the present root.
            state.started = int(self.wall())
        except Exception as exc:  # noqa: BLE001 - includes CycleError
            log.error("%s cycle failed: %s", board, exc)
        finally:
            # The grace starts whether or not the cycle completed. A port that
            # failed to come back must not be hammered every sweep either.
            state.last_cycle = self.clock()
            if state.switched_off and self.switch_on(board):
                log.error("%s power restored after the failed cycle", board)

    # -- the loop ---------------------------------------------------------

    def stop_on_signals(self) -> None:
        # Not in __init__: signal.signal only works from the main thread.
        signal.signal(signal.SIGTERM, self._request_shutdown)
        signal.signal(signal.SIGINT, self._request_shutdown)

    def _request_shutdown(self, signum, frame) -> None:  # noqa: ARG002 - signal handler signature
        self._shutdown = True
        # From a thread: the main thread, which runs this handler, may be inside
        # the event's own wait at this moment, and then set() would wait for
        # itself for ever.
        threading.Thread(target=self._stop.set, daemon=True).start()

    def run(self) -> int:
        """Sweep until told to stop, or until the world stops making sense.

        Returns the process exit code. Non-zero means "restart me": either a
        sweep raised, which is structural (a bad config, an unreadable switch
        list, a bug), or enough consecutive sweeps were unhealthy that
        continuing to log into the journal would be the only thing this
        service was achieving.
        """
        self.stop_on_signals()
        log.info(
            "fleet watchdog starting: mode=%s interval=%.0fs threshold=%d "
            "cycles=%d camera-threshold=%d camera-cycles=%d off=%.0fs "
            "exit-after=%d unhealthy sweeps; "
            "the first sweep only observes",
            self.cfg.mode, self.cfg.interval, self.cfg.fail_threshold, self.cfg.max_recovery_attempts,
            self.cfg.camera_fail_threshold, self.cfg.max_camera_cycles,
            self.cfg.poe_off_seconds,
            self.cfg.unhealthy_exit_after,
        )
        if self.cfg.mode == "link":
            seen = sum(1 for state in self.states.values() if state.link_up_at is not None)
            if seen:
                log.info("the memory holds when %d port(s) last had a link up", seen)
            else:
                log.warning(
                    "the memory holds no port whose link was seen up (first start, or %s/ports.json removed): "
                    "nothing is cut until a link has been seen up", self.cfg.state_dir,
                )
        unhealthy_streak = 0
        while not self._shutdown:
            started = self.clock()
            try:
                decision = self.sweep()
            except (memory.MemoryUnusable, RootUnusable) as exc:
                log.error("%s. Stopping: this service must not act without it.", exc)
                return 1
            except Exception:
                log.exception(
                    "sweep failed; exiting so systemd restarts the service"
                )
                return 1
            if self._shutdown:
                break
            if decision.unhealthy:
                unhealthy_streak += 1
                log.error(
                    "unhealthy sweep %d of %d: %s",
                    unhealthy_streak, self.cfg.unhealthy_exit_after, decision.unhealthy,
                )
                if unhealthy_streak >= self.cfg.unhealthy_exit_after:
                    log.error(
                        "%d consecutive unhealthy sweeps; exiting so systemd "
                        "restarts the service. If this repeats, systemd will "
                        "mark the unit failed, which is the intent: this "
                        "watchdog is not watching anything.",
                        unhealthy_streak,
                    )
                    return 1
            else:
                if unhealthy_streak:
                    log.warning(
                        "recovered after %d unhealthy sweep(s)", unhealthy_streak
                    )
                unhealthy_streak = 0
            # Sweeps never overlap. A sweep that overruns simply starts the
            # next one immediately rather than stacking.
            self.wait(max(0.0, self.cfg.interval - (self.clock() - started)))
        log.info("fleet watchdog stopping")
        return 0
