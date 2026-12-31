"""What to cycle, what to clear, and why. Pure: no I/O, no clock, no sleeping.

Every rule here is a decision the service then carries out. Keeping the rules
free of I/O is what lets them be tested exhaustively with a fake clock, which
matters because the failure mode of getting them wrong is rebooting a fleet.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, replace
from typing import Iterable, MutableMapping

from fleet_watchdog.config import WatchdogConfig
from fleet_watchdog.root import Root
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
    # Its ssh server answered, but did not let us in or could not run the command.
    refused: bool = False
    # Its ssh server has another host key than the boards' root: not one of ours.
    foreign: bool = False
    # When it started, in seconds since 1970. Known when its uptime is.
    started: float | None = None

    @property
    def login_worked(self) -> bool:
        """It sent its uptime, whatever became of the rest of the command."""
        return self.uptime_s is not None


@dataclass
class BoardState:
    consecutive_failures: int = 0
    last_cycle: float | None = None
    # Our login has worked on this port, so what is on it is a board of ours.
    # Kept across restarts, as is all that memory.py names.
    answered: bool = False
    # When the board there last started, as far as we know. Whole seconds since 1970.
    started: int | None = None
    # When this service last saw the port's link up. Whole seconds since 1970. The narrow mode cuts only a port whose
    # link it saw up within link_seen_window: a board that was up and did not come back.
    link_up_at: int | None = None
    # Sweeps in a row that saw the link up; not kept. The narrow mode gives the cap back at two.
    link_up_sweeps: int = 0
    # This service switched the port off and has not yet seen it on again.
    switched_off: bool = False
    # Power cycles for not answering since the login last worked.
    unanswered_cycles: int = 0
    # Attempts to clear a PoE fault on this port. Reset when it is seen in
    # service again.
    recovery_attempts: int = 0
    # Consecutive sweeps with a camera and no video.
    camera_failures: int = 0
    # Power cycles for the camera since it last sent video.
    camera_cycles: int = 0


class Reason(str, enum.Enum):
    UNREACHABLE = "unreachable"
    CAMERA = "camera sends no video"
    # The narrow mode's only reason (decide_link): the port draws power, its link is down and nothing answers a ping.
    NO_LINK = "draws power, no link, no answer to a ping"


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
    # The root is being updated, or was just now (root.Root.hold): no restarts,
    # no counting, and no board's silence is a failure.
    hold: str | None = None
    hold_alarm: bool = False
    # Boards that run, but refuse our login, or run on from before the last
    # update of the root and lost something by it. Never restarted. Too many of
    # them are a fault of the service, like too many that do not answer.
    stale: tuple[tuple[Board, str], ...] = ()
    # Switches on which too much fails at once to be the boards' fault, with
    # what fails. The rest of the service goes on.
    held_switches: tuple[tuple[int, str], ...] = ()
    held_cameras: tuple[tuple[int, str], ...] = ()
    # What the limit on power cycles in one sweep leaves for the next one.
    waiting: tuple[tuple[Board, Reason], ...] = ()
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


def ports_to_recover(
    snapshots: Iterable[PortSnapshot],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
) -> tuple[
    list[Board],
    list[tuple[Board, str]],
    list[tuple[Board, str]],
]:
    """Sort the ports that are not in service into (PoE fault to clear, needs
    attention, left alone).

    * **FAULT** -- the switch cut the port to protect itself from an
      over-current or a short. Never a deliberate operator state, and nothing
      in the platform can produce one on purpose, so clearing it needs no
      permission.
    * **admin-disabled** -- somebody told the switch to stop supplying the
      port: the board page's PoE control (snmp_switch.LibraryPort.set) turns a
      port off and LEAVES it off, with no timer. Re-enabling those would make
      the site's own off switch stop working within five minutes. They are
      reported on every sweep and never touched. A port that this service
      switched off is no business of this function: the service remembers it
      (BoardState.switched_off) and switches it on before it does anything else.

    Excluded ports never reach here -- scan_ports drops them.

    A port that will not stay recovered is a hardware problem, and re-arming
    it every five minutes is both useless and unkind to the hardware, so give
    up after cfg.max_recovery_attempts and keep saying so.
    """
    faulted: list[Board] = []
    attention: list[tuple[Board, str]] = []
    left_alone: list[tuple[Board, str]] = []
    for snap in snapshots:
        state = states.setdefault(snap.board, BoardState())
        if snap.unreadable:
            # We do not know what is wrong, so we must not guess at a fix --
            # but saying nothing would drop the port out of every rule here.
            # Report it every sweep and leave the recovery budget untouched.
            attention.append((
                snap.board,
                "PoE state unreadable (detect=unknown); not acting on it",
            ))
        elif snap.powered_off:
            if not state.switched_off:
                left_alone.append((
                    snap.board,
                    "PoE is switched off and this service did not switch it "
                    "off. Leaving it alone: the board page's PoE control "
                    "holds a port off deliberately. If nobody meant this, "
                    "turn it back on there or with fpgas-switch",
                ))
        elif snap.faulted:
            if state.recovery_attempts >= cfg.max_recovery_attempts:
                attention.append((
                    snap.board,
                    f"PoE fault, not gone after {state.recovery_attempts} attempts "
                    f"to clear it; needs on-site attention",
                ))
            elif not _in_boot_grace(state, cfg, now):
                faulted.append(snap.board)
        else:
            # Delivering, or SEARCHING: a live port with nothing drawing on
            # it, which is what an empty socket and a successfully cleared
            # fault both look like. Either way the port is in service, so
            # forget the attempts -- a fault months from now deserves a full
            # budget rather than inheriting an exhausted one.
            state.recovery_attempts = 0
            if snap.link_switched_off:
                left_alone.append((
                    snap.board,
                    "the port's link is switched off at the switch, so no board "
                    "can answer. Leaving it alone and not checking it. If nobody "
                    "meant this, switch the link on at the switch dashboard",
                ))
    return faulted, attention, left_alone


def boards_without_power(
    snapshots: Iterable[PortSnapshot], states: MutableMapping[Board, BoardState]
) -> list[tuple[Board, str]]:
    """The boards of ours whose port gives no power, and what the switch says.
    They cannot be asked, so nothing else in a sweep would name them."""
    return [
        (snap.board, "switched off" if snap.powered_off else snap.detect.value)
        for snap in snapshots
        if not snap.delivering and states.get(snap.board, BoardState()).answered
    ]


def _judge_cameras(
    observations: Iterable[Observation],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
) -> tuple[list[Board], list[Board], list[Board]]:
    """(boards judged on their camera, those of them without video, given up).

    A board that has used up its power cycles is not judged: nothing is left
    to decide about it, and a camera known to be dead is no evidence against
    the stream server.

    Clears camera_failures where there is video, or no camera, and gives
    camera_cycles back to a board that sends video. A board that has just
    started is not judged either: its camera is still starting, and what it did
    before the restart no longer counts.
    """
    cameras: list[Board] = []
    dark: list[Board] = []
    given_up: list[Board] = []
    for obs in observations:
        if not obs.ok:
            continue
        state = states[obs.board]
        if obs.camera is not Camera.NO_VIDEO:
            state.camera_failures = 0
            if obs.camera is Camera.WORKING:
                state.camera_cycles = 0
                cameras.append(obs.board)
        elif _in_boot_grace(state, cfg, now) or (
            obs.uptime_s is not None and obs.uptime_s < cfg.boot_grace
        ):
            state.camera_failures = 0
        elif state.camera_cycles < cfg.max_camera_cycles:
            cameras.append(obs.board)
            dark.append(obs.board)
        else:
            given_up.append(obs.board)
    return cameras, dark, given_up


def _mostly_failing(failed: int, total: int, cfg: WatchdogConfig) -> bool:
    return failed >= cfg.breaker_min_failures and failed > cfg.breaker_fraction * total


def _switches_failing(
    failed: list[Board], judged: list[Board], cfg: WatchdogConfig, what: str
) -> dict[int, str]:
    """The switches on which the breaker's limits are passed, and by how much."""
    held = {}
    for switch in sorted({board.switch for board in failed}):
        bad = sum(1 for board in failed if board.switch == switch)
        all_there = sum(1 for board in judged if board.switch == switch)
        if _mostly_failing(bad, all_there, cfg):
            held[switch] = f"{bad} of {all_there} {what}"
    return held


def runs_old_root(state: BoardState, root: Root) -> bool:
    return root.generation is not None and (state.started is None or state.started < root.generation)


def decide(
    observations: Iterable[Observation],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
    first_sweep: bool,
    root: Root = Root(),
    spent: int = 0,
) -> Decision:
    """Fold one sweep's observations into per-board state and an action list.

    `spent` is how many power cycles this sweep has made already.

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
            # The same start gives a slightly other time on every sweep.
            if obs.started is not None and (state.started is None or abs(obs.started - state.started) > 60):
                state.started = max(0, int(obs.started))
        elif not obs.internal:
            # An internal error says nothing about the board, so it leaves the
            # count as it was.
            state.consecutive_failures += 1

    # Only a port our login has worked on holds a board of ours. Anything may be
    # plugged into the others, or has been plugged into this one since, and a
    # power cycle is not ours to give it.
    ours = [o for o in observations if states[o.board].answered and not o.foreign]
    strangers = tuple(
        (o.board, _stranger(states[o.board], o))
        for o in observations if o.foreign or not states[o.board].answered
    )
    # A board that runs on from before the last update, when all the others have
    # rebooted, was told to. Its files are stale, so that it has lost its camera
    # says nothing. And a board that refuses our login runs, whatever root it
    # has: only silence is a reason to restart it.
    stale = [
        o for o in ours
        if o.refused or (
            runs_old_root(states[o.board], root)
            and ((o.login_worked and not o.ok) or o.camera is Camera.NO_VIDEO)
        )
    ]
    not_judged = {o.board for o in stale}
    judged = [o for o in ours if o.board not in not_judged]
    failed = [o for o in judged if not o.ok]

    def start_counting_again(boards: Iterable[Board]) -> None:
        for board in boards:
            states[board].consecutive_failures = 0
            states[board].camera_failures = 0

    start_counting_again([*not_judged, *(o.board for o in observations if o.foreign)])

    cameras, dark, camera_given_up = _judge_cameras(judged, states, cfg, now)
    # All of them at once is the stream server, however few they are; except
    # one alone, which cannot be told from a camera that is dead.
    camera_breaker = (len(dark) == len(cameras) and len(cameras) > 1) or _mostly_failing(
        len(dark), len(cameras), cfg
    )
    held_cameras = _switches_failing(dark, cameras, cfg, "cameras send no video")
    for board in dark:
        # Under the breaker the failure is not the board's. Start its count
        # again, or the first sweep after the stream server's return would
        # restart every board whose camera is not back yet.
        if camera_breaker or board.switch in held_cameras:
            states[board].camera_failures = 0
        else:
            states[board].camera_failures += 1

    attention = [
        (board, f"camera sends no video, after {states[board].camera_cycles} power cycles "
                f"for it; not cycling again, needs on-site attention")
        for board in camera_given_up
    ]
    seen = Decision(
        occupied=len(observations),
        ours=len(ours),
        failed=len(failed),
        strangers=strangers,
        internal_errors=sum(1 for o in observations if o.internal),
        hold=root.hold,
        hold_alarm=root.alarm,
        stale=tuple((o.board, _what_is_stale(o, states[o.board], root)) for o in stale),
        cameras=len(cameras),
        dark=tuple(dark),
        camera_breaker=camera_breaker,
        held_cameras=tuple(held_cameras.items()),
        attention=tuple(attention),
    )

    # Finding nothing is not the same as finding nothing wrong. Every switch
    # unreachable, a wrong community, an empty switch list and a healthy but
    # unpopulated site all produce occupied=0, and only the last is benign --
    # and that one does not happen at a site that exists to host boards.
    if not observations:
        return replace(seen, unhealthy="no occupied ports found on any switch")

    # While the root changes every board may refuse our login, and after it they
    # all reboot. What is seen now says nothing about a board, or about us.
    if root.hold:
        start_counting_again(o.board for o in observations)
        return seen

    # Nor is there anything to watch when no board is ours: a key that no
    # board accepts, or a service that has given up on all of them.
    if not ours:
        return replace(
            seen,
            unhealthy=f"none of the {len(observations)} powered ports holds a board that "
                      f"answers our login, or has answered it",
        )

    # The watchdog is far likelier to be broken than most of the fleet is. A
    # wrong key, a wrong user, a routing fault or a changed NFS root host key
    # all look exactly like a dead fleet from here. The counts start again, or
    # the first sweep after the cause is gone would restart every board that is
    # not back yet.
    bad = [o.board for o in (*failed, *stale)]
    if _mostly_failing(len(bad), len(ours), cfg):
        start_counting_again([*(o.board for o in failed), *dark])
        return replace(
            seen,
            breaker_tripped=True,
            unhealthy=f"circuit breaker: {len(bad)} of {len(ours)} boards failed "
                      f"({len(failed)} do not answer, {len(stale)} refuse our login or run an old root)",
        )

    # The same for one switch: its trunk, or its network, not its boards.
    held = _switches_failing(
        bad, [o.board for o in ours], cfg, "boards do not answer or refuse our login"
    )
    start_counting_again(b for b in [*(o.board for o in failed), *dark] if b.switch in held)
    seen = replace(seen, held_switches=tuple(held.items()))

    if first_sweep:
        return seen

    wanted: list[tuple[Board, Reason]] = []
    # The longest silent first, so that the limit below passes over nobody for ever.
    for obs in sorted(failed, key=lambda o: -states[o.board].consecutive_failures):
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
        wanted.append((obs.board, Reason.UNREACHABLE))

    wanted.extend(
        (board, Reason.CAMERA) for board in dark
        if states[board].camera_failures >= cfg.camera_fail_threshold
    )
    room = max(0, cfg.max_cycles_per_sweep - spent)
    return replace(
        seen, cycles=tuple(wanted[:room]), waiting=tuple(wanted[room:]), attention=tuple(attention)
    )


def _what_is_stale(obs: Observation, state: BoardState, root: Root) -> str:
    if obs.refused:
        what = "refuses our login or cannot run our command"
    else:
        what = "sends no video" if obs.ok else "does not say how its camera is"
    why = ""
    if runs_old_root(state, root):
        held = "the fleet's reboots are held by the inhibit file" if root.inhibited else "its reboot was held, or is still to come"
        why = f" It runs on from before the last update of the root: {held}."
    detail = obs.camera_detail if obs.ok else obs.error
    return f"runs, so it is not restarted, but {what}.{why} It says: {detail}"


def _stranger(state: BoardState, obs: Observation) -> str:
    if obs.foreign:
        return f"not a board of ours: its ssh host key is not that of the boards' root, so it is another machine, or runs an old root. Not restarted: {obs.error}"
    what = (
        f"given up after {state.unanswered_cycles} power cycles without an answer"
        if state.unanswered_cycles else "our login has never worked on this port"
    )
    return f"{what}, so it is not restarted: {obs.error}"


# -- the narrow mode ---------------------------------------------------------
#
# cfg.mode "link", the default. A port is cut only when, for cfg.fail_threshold sweeps in a row, the switch reads its
# link DOWN while its PoE is DELIVERING (the Pi draws power and never brought its Ethernet up: the Pi 3B+ that hang in
# their boot firmware sat at 1.9 W with the link down) and nothing answers a ping at the port's address, and nobody
# switched the port's power or link off.
#
# No visitor can be on such a board: a visitor reaches a board only over its Ethernet, and the link is down. So this
# mode needs to know nothing of claims or sessions, and it never logs in: a refused or slow login, and the camera, take
# no part in it. Whatever a visitor does on a board whose link is up, the board is never counted here.


@dataclass(frozen=True)
class LinkDecision:
    cycles: tuple[tuple[Board, Reason], ...] = ()
    waiting: tuple[tuple[Board, Reason], ...] = ()
    # Ports that meet every condition now, and how many sweeps in a row they have.
    dead: tuple[tuple[Board, int], ...] = ()
    # Ports this sweep does not judge, and why: a ping that could not be sent, a PoE state the switch gave unreadably.
    unknown: tuple[tuple[Board, str], ...] = ()
    # Ports with power and no link that are not judged because their link was not seen up lately: when it last was.
    stale: tuple[tuple[Board, str], ...] = ()
    attention: tuple[tuple[Board, str], ...] = ()
    hold: str | None = None
    hold_alarm: bool = False
    breaker_tripped: bool = False
    delivering: int = 0
    unhealthy: str | None = None


def seen_up_lately(state: BoardState, cfg: WatchdogConfig, wall: float) -> bool:
    """This service saw the port's link up within cfg.link_seen_window. A time ahead of the clock (a clock set back,
    a file written by hand) is not "lately": it would keep a long-dead port a candidate until the clock caught up."""
    return state.link_up_at is not None and 0 <= wall - state.link_up_at <= cfg.link_seen_window


def link_dead(snap: PortSnapshot) -> bool:
    """The switch's half of the rule: powered by its own PoE, switched on by everybody, and no link."""
    return snap.delivering and not snap.powered_off and snap.link_enabled and snap.link_up is False


def decide_link(
    snapshots: list[PortSnapshot],
    answers: dict[Board, bool | str],
    states: MutableMapping[Board, BoardState],
    cfg: WatchdogConfig,
    now: float,
    first_sweep: bool,
    root: Root,
    spent: int = 0,
    *,
    wall: float,
) -> LinkDecision:
    """Which ports to cut in the narrow mode. `answers` holds, for each port that link_dead() names, whether something
    answered a ping at its address (True or False), or why the ping could not be sent (a string). `now` is the
    monotonic clock of the boot grace; `wall` is seconds since 1970, for link_up_at, which outlives a restart.

    A port counts only if this service saw its link up within cfg.link_seen_window: it is for a board that was up and
    did not come back. So a fresh start, with no memory, cuts nothing until it has seen a link up; and a port that has
    had no link for longer than the window (a board long dead, a device that never makes a link) is left to a person."""
    if not snapshots:
        return LinkDecision(unhealthy="no access port found on any switch")
    dead: list[Board] = []
    unknown: list[tuple[Board, str]] = []
    stale: list[tuple[Board, str]] = []
    for snap in snapshots:
        state = states.setdefault(snap.board, BoardState())
        if snap.unreadable:
            unknown.append((snap.board, "PoE state unreadable (detect=unknown); not judged"))
            state.consecutive_failures = 0
            state.link_up_sweeps = 0
            continue
        if snap.link_up:
            state.link_up_at = int(wall)
            state.consecutive_failures = 0
            # It came up: the next fault has the whole budget again. Only once its link is seen up at two sweeps in a
            # row outside the boot grace: a link that comes up for a moment in a netboot, or flaps, is not a board
            # that came up. A link up for seconds between two sweeps is never seen at all.
            if _in_boot_grace(state, cfg, now):
                state.link_up_sweeps = 0
            else:
                state.link_up_sweeps += 1
                if state.link_up_sweeps >= 2:
                    state.unanswered_cycles = 0
            continue
        state.link_up_sweeps = 0
        if snap.link_up is None and snap.delivering and not snap.powered_off and snap.link_enabled:
            unknown.append((snap.board, "the switch reports its link neither up nor down; not judged"))
            state.consecutive_failures = 0
            continue
        if not link_dead(snap):
            state.consecutive_failures = 0
            continue
        if not seen_up_lately(state, cfg, wall):
            # Not a board that was up and did not come back: this service never saw its link up, or not within the
            # window. A person's job. Not pinged either.
            seen_up = "never" if state.link_up_at is None else f"{(wall - state.link_up_at) / 3600:.1f} h ago"
            stale.append((snap.board, seen_up))
            state.consecutive_failures = 0
            continue
        answer = answers.get(snap.board, "not pinged")
        if isinstance(answer, str):
            unknown.append((snap.board, f"the ping could not be sent ({answer}); not judged"))
            state.consecutive_failures = 0
        elif answer:
            # Something answers at its address: not a board that never came up.
            state.consecutive_failures = 0
        elif _in_boot_grace(state, cfg, now):
            # Cut by us a short time ago and still booting: never a second cut inside the grace, nor counting.
            state.consecutive_failures = 0
        else:
            state.consecutive_failures += 1
            dead.append(snap.board)
    seen = LinkDecision(
        dead=tuple((b, states[b].consecutive_failures) for b in dead),
        unknown=tuple(unknown),
        stale=tuple(stale),
        delivering=sum(1 for s in snapshots if s.delivering),
    )
    if root.hold:
        for board in dead:
            states[board].consecutive_failures = 0
        return replace(seen, hold=root.hold, hold_alarm=root.alarm)
    powered = [s.board for s in snapshots if s.delivering]
    if _mostly_failing(len(dead), seen.delivering, cfg) or _switches_failing(dead, powered, cfg, "no link"):
        # Most delivering ports judged dead at once (link down, seen up within the window, no ping answer, outside
        # the boot grace), on all switches or on one, is a switch, its firmware or the power, not the boards. A port
        # whose link was never seen up lately, or that answers a ping, is not counted.
        for board in dead:
            states[board].consecutive_failures = 0
        return replace(seen, breaker_tripped=True)
    if first_sweep:
        return seen
    wanted: list[tuple[Board, Reason]] = []
    attention: list[tuple[Board, str]] = []
    for board in sorted(dead, key=lambda b: -states[b].consecutive_failures):
        state = states[board]
        if state.consecutive_failures < cfg.fail_threshold:
            continue
        if state.unanswered_cycles >= cfg.max_recovery_attempts:
            attention.append((
                board,
                f"draws power with no link after {state.unanswered_cycles} power cycles for it; given up until its "
                f"link comes up. Needs on-site attention",
            ))
            continue
        wanted.append((board, Reason.NO_LINK))
    room = max(0, cfg.max_cycles_per_sweep - spent)
    return replace(seen, cycles=tuple(wanted[:room]), waiting=tuple(wanted[room:]), attention=tuple(attention))
