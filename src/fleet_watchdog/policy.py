"""What to cycle, what to clear, and why. Pure: no I/O, no clock, no sleeping.

Every rule here is a decision the service then carries out. Keeping the rules
free of I/O is what lets them be tested exhaustively with a fake clock, which
matters because the failure mode of getting them wrong is rebooting a fleet.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import AbstractSet, Iterable, MutableMapping

from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.switches import Board, PortSnapshot


class Camera(str, enum.Enum):
    """What a board's own fpgas-cam.service says about its camera."""

    WORKING = "working"
    NONE = "no camera"
    NO_PACKAGE = "no camera package"
    NO_VIDEO = "no video"


@dataclass(frozen=True)
class Observation:
    board: Board
    # The board answered. Says nothing about its camera.
    ok: bool
    uptime_s: float | None
    error: str | None
    # None when the board did not answer, so nothing is known.
    camera: Camera | None = None
    # With NO_VIDEO, the state of the unit, for the journal.
    camera_detail: str = ""
    # True when the probe itself raised rather than the board failing to
    # answer. Counts as a failure (it is evidence the watchdog is broken, so
    # it should feed the breaker) but never justifies cutting power: a bug in
    # this process is not a reason to reboot somebody's hardware.
    internal: bool = False

    @property
    def login_worked(self) -> bool:
        """It sent its uptime, whatever became of the rest of the command."""
        return self.uptime_s is not None


@dataclass
class BoardState:
    consecutive_failures: int = 0
    last_cycle: float | None = None
    # Our login has worked on this port, so what is on it is a board of ours.
    # Kept across restarts, as are the two counts of cycles below (memory.py).
    answered: bool = False
    # Power cycles for not answering since the login last worked.
    unanswered_cycles: int = 0
    # Consecutive failed attempts to bring this port back into service, by
    # either route. Reset the moment the port is seen delivering again.
    recovery_attempts: int = 0
    # Consecutive sweeps with a camera and no video.
    camera_failures: int = 0
    # Power cycles for the camera since it last sent video.
    camera_cycles: int = 0


class Reason(str, enum.Enum):
    UNREACHABLE = "unreachable"
    CAMERA = "camera sends no video"


@dataclass(frozen=True)
class Decision:
    cycles: tuple[tuple[Board, Reason], ...] = ()
    breaker_tripped: bool = False
    # Powered ports that were looked at; of them, those our login has ever
    # worked on; and of those, the ones that do not answer now.
    occupied: int = 0
    ours: int = 0
    failed: int = 0
    # The other powered ports, and what is known about each. Never restarted,
    # in no breaker, reported every sweep.
    strangers: tuple[tuple[Board, str], ...] = ()
    internal_errors: int = 0
    # How many boards have a camera and are judged on it, and which of them
    # send no video.
    cameras: int = 0
    dark: tuple[Board, ...] = ()
    # So many cameras are dark that the stream server is the likely cause. Not
    # `unhealthy`: dead boards are still restarted, and a restart of this
    # service repairs no stream server.
    camera_breaker: bool = False
    # Boards this service has given up on, and why. Reported every sweep.
    attention: tuple[tuple[Board, str], ...] = ()
    # Why this sweep counts as unhealthy, or None. The service exits after
    # cfg.unhealthy_exit_after consecutive unhealthy sweeps so that systemd
    # restarts it and, if the condition persists, gives up and marks the unit
    # failed -- which is the only state anything outside the journal can see.
    unhealthy: str | None = None


def _in_boot_grace(state: BoardState, cfg: WatchdogConfig, now: float) -> bool:
    return state.last_cycle is not None and (now - state.last_cycle) < cfg.boot_grace


class Recovery(str, enum.Enum):
    """Why a port needs putting back into service."""

    FAULT = "PoE fault"
    POWERED_OFF = "admin-disabled"


def ports_to_recover(
    snapshots: Iterable[PortSnapshot],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
    stranded: AbstractSet[Board] = frozenset(),
) -> tuple[
    list[tuple[Board, Recovery]],
    list[tuple[Board, str]],
    list[tuple[Board, str]],
]:
    """Sort unusable ports into (recover, needs attention, left alone).

    A port that is not DELIVERING is not a board to probe, so nothing the
    watchdog does to boards can reach it. Two states put it there, and they
    are not equivalent:

    * **FAULT** -- the switch cut the port to protect itself from an
      over-current or a short. Never a deliberate operator state, and nothing
      in the platform can produce one on purpose, so clearing it needs no
      permission.
    * **admin-disabled** -- somebody told the switch to stop supplying the
      port. That somebody is usually a person: the board page's PoE control
      (snmp_switch.LibraryPort.set) turns a port off and LEAVES it off, with
      no timer. Re-enabling those would make the site's own off switch stop
      working within five minutes. So only ports this process turned off and
      failed to turn back on -- `stranded` -- are re-enabled. Every other
      admin-disabled port is reported on every sweep and never touched.

    `stranded` is in-memory and does not survive a restart, which is why the
    reporting matters: after a restart a port this service left off is
    indistinguishable from one a person switched off, so it is named every
    sweep rather than quietly fixed or quietly ignored.

    Excluded ports never reach here -- scan_ports drops them -- so the
    exclusion list remains the way to make the watchdog ignore a port.

    A port that will not stay recovered is a hardware problem, and re-arming
    it every five minutes is both useless and unkind to the hardware, so give
    up after cfg.max_recovery_attempts and keep saying so.
    """
    recover: list[tuple[Board, Recovery]] = []
    attention: list[tuple[Board, str]] = []
    left_alone: list[tuple[Board, str]] = []
    for snap in snapshots:
        if snap.unreadable:
            # We do not know what is wrong, so we must not guess at a fix --
            # but saying nothing would drop the port out of every rule here.
            # Report it every sweep and leave the recovery budget untouched.
            attention.append((
                snap.board,
                "PoE state unreadable (detect=unknown); not acting on it",
            ))
            continue
        if snap.faulted:
            why = Recovery.FAULT
        elif snap.powered_off:
            if snap.board not in stranded:
                left_alone.append((
                    snap.board,
                    "PoE is switched off and this service did not switch it "
                    "off. Leaving it alone: the board page's PoE control "
                    "holds a port off deliberately. If nobody meant this, "
                    "turn it back on there or with fpgas-switch",
                ))
                continue
            why = Recovery.POWERED_OFF
        else:
            # Delivering, or SEARCHING: a live port with nothing drawing on
            # it, which is what an empty socket and a successfully cleared
            # fault both look like. Either way the port is in service, so
            # forget the attempts -- a fault months from now deserves a full
            # budget rather than inheriting an exhausted one.
            states.setdefault(snap.board, BoardState()).recovery_attempts = 0
            if snap.link_switched_off:
                left_alone.append((
                    snap.board,
                    "the port's link is switched off at the switch, so no board "
                    "can answer. Leaving it alone and not checking it. If nobody "
                    "meant this, switch the link on at the switch dashboard",
                ))
            continue
        state = states.setdefault(snap.board, BoardState())
        if state.recovery_attempts >= cfg.max_recovery_attempts:
            attention.append((
                snap.board,
                f"{why.value}, still not delivering after "
                f"{state.recovery_attempts} recovery attempts; needs on-site "
                f"attention",
            ))
            continue
        if _in_boot_grace(state, cfg, now):
            continue
        recover.append((snap.board, why))
    return recover, attention, left_alone


def _judge_cameras(
    observations: Iterable[Observation],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
) -> tuple[list[Board], list[Board], int, bool]:
    """(boards with a camera and no video, those given up, boards with a camera, breaker).

    A board that has used up its power cycles is in neither number: nothing is
    left to decide about it, and a camera known to be dead is no evidence
    against the stream server.

    Updates each board's camera_failures, and gives camera_cycles back to a
    board that sends video. A board that has just started is left out of both
    numbers: its camera is still starting, and what it did before the restart
    no longer counts.
    """
    dark: list[Board] = []
    given_up: list[Board] = []
    working = 0
    for obs in observations:
        if not obs.ok:
            continue
        state = states[obs.board]
        if obs.camera is not Camera.NO_VIDEO:
            state.camera_failures = 0
            if obs.camera is Camera.WORKING:
                state.camera_cycles = 0
                working += 1
        elif _in_boot_grace(state, cfg, now) or (
            obs.uptime_s is not None and obs.uptime_s < cfg.boot_grace
        ):
            state.camera_failures = 0
        elif state.camera_cycles < cfg.max_camera_cycles:
            dark.append(obs.board)
        else:
            given_up.append(obs.board)

    cameras = working + len(dark)
    # All of them at once is the stream server, however few they are; except
    # one alone, which cannot be told from a camera that is dead.
    breaker = (len(dark) == cameras and cameras > 1) or _mostly_failing(len(dark), cameras, cfg)
    for board in dark:
        # Under the breaker the failure is not the board's. Start its count
        # again, or the first sweep after the stream server's return would
        # restart every board whose camera is not back yet.
        states[board].camera_failures = 0 if breaker else states[board].camera_failures + 1
    return dark, given_up, cameras, breaker


def _mostly_failing(failed: int, total: int, cfg: WatchdogConfig) -> bool:
    return failed >= cfg.breaker_min_failures and failed > cfg.breaker_fraction * total


def decide(
    observations: Iterable[Observation],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
    first_sweep: bool,
) -> Decision:
    """Fold one sweep's observations into per-board state and an action list.

    Updates each board's failure counts in place, and whether it is ours. Never
    touches last_cycle or adds to a count of cycles: only a cycle that is made
    may, and this function makes none.
    """
    observations = list(observations)
    for obs in observations:
        state = states.setdefault(obs.board, BoardState())
        if obs.login_worked:
            state.answered = True
            state.unanswered_cycles = 0
            state.consecutive_failures = 0
        elif not obs.internal:
            # An internal error says nothing about the board, so it leaves the
            # count as it was.
            state.consecutive_failures += 1

    # Only a port our login has worked on holds a board of ours. Anything may be
    # plugged into the others, and a power cycle is not ours to give it.
    ours = [o for o in observations if states[o.board].answered]
    strangers = tuple(
        (o.board, _stranger(states[o.board], o)) for o in observations if not states[o.board].answered
    )
    failed = [o for o in ours if not o.ok]
    dark, given_up, cameras, camera_breaker = _judge_cameras(observations, states, cfg, now)
    attention = [
        (board, f"camera sends no video, after {states[board].camera_cycles} power cycles "
                f"for it; not cycling again, needs on-site attention")
        for board in given_up
    ]
    counts = {
        "cameras": cameras,
        "dark": tuple(dark),
        "camera_breaker": camera_breaker,
        "strangers": strangers,
        "occupied": len(observations),
        "ours": len(ours),
        "failed": len(failed),
        "internal_errors": sum(1 for o in observations if o.internal),
    }

    # Finding nothing is not the same as finding nothing wrong. Every switch
    # unreachable, a wrong community, an empty switch list and a healthy but
    # unpopulated site all produce occupied=0, and only the last is benign --
    # and that one does not happen at a site that exists to host boards.
    if not observations:
        return Decision(unhealthy="no occupied ports found on any switch", attention=tuple(attention), **counts)

    # Nor is there anything to watch when no board is ours: a key that no
    # board accepts, or a service that has given up on all of them.
    if not ours:
        return Decision(
            unhealthy=f"none of the {len(observations)} powered ports holds a board that "
                      f"answers our login, or has answered it",
            attention=tuple(attention),
            **counts,
        )

    # The watchdog is far likelier to be broken than most of the fleet is. A
    # wrong key, a wrong user, a routing fault or a changed NFS root host key
    # all look exactly like a dead fleet from here.
    if _mostly_failing(len(failed), len(ours), cfg):
        return Decision(
            breaker_tripped=True,
            unhealthy=f"circuit breaker: {len(failed)} of {len(ours)} boards failed",
            attention=tuple(attention),
            **counts,
        )

    if first_sweep:
        return Decision(attention=tuple(attention), **counts)

    cycles: list[tuple[Board, Reason]] = []

    for obs in failed:
        state = states[obs.board]
        if obs.internal:
            # The watchdog broke, not the board. Reported loudly by the probe
            # layer; acting on it would cut power over our own bug.
            continue
        if state.consecutive_failures < cfg.fail_threshold:
            continue
        # Without this, a board taking three minutes to boot would be cut again
        # mid-boot every sweep and never come up.
        if _in_boot_grace(state, cfg, now):
            continue
        if state.unanswered_cycles >= cfg.max_recovery_attempts:
            state.answered = False
            attention.append((
                obs.board,
                f"does not answer, after {state.unanswered_cycles} power cycles for it; "
                f"giving it up until our login works on it again. Needs on-site attention",
            ))
            continue
        cycles.append((obs.board, Reason.UNREACHABLE))

    cycles.extend(
        (board, Reason.CAMERA) for board in dark
        if states[board].camera_failures >= cfg.camera_fail_threshold
    )
    return Decision(cycles=tuple(cycles), attention=tuple(attention), **counts)


def _stranger(state: BoardState, obs: Observation) -> str:
    what = (
        f"given up after {state.unanswered_cycles} power cycles without an answer"
        if state.unanswered_cycles else "our login has never worked on this port"
    )
    return f"{what}, so it is not restarted: {obs.error}"
