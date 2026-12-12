"""Ask one board whether it is alive, and whether its camera sends video.

/proc/uptime rather than `uptime -s`: netbooted Pis have no RTC, so a boot
timestamp is only as trustworthy as NTP, while seconds-since-boot needs no
clock at all.

The camera comes from the board's own fpgas-cam.service (fpgas.online-cam):
"active" means that the gateway acknowledges its video, and the unit restarts
itself when it does not. Nothing on the gateway is asked.
"""

from __future__ import annotations

import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable

from .config import WatchdogConfig
from .policy import Camera, Observation
from .switches import Board

log = logging.getLogger("fleet_watchdog")

CAMERA_UNIT = "fpgas-cam.service"
CAMERA_PROPERTIES = ("LoadState", "ActiveState", "SubState", "Result", "ExecMainStatus")
#: The status fpgas-cam.service ends with, and stays ended, when it finds no camera.
NO_CAMERA_STATUS = "78"

# One command, so one login per sweep. The uptime comes first: once it is
# there the board has answered, whatever happens to the rest.
REMOTE_COMMAND = (
    f"cat /proc/uptime; systemctl show --property={','.join(CAMERA_PROPERTIES)} {CAMERA_UNIT}"
)

#: Every value systemd has for ActiveState (systemctl --state=help).
ACTIVE_STATES = frozenset({
    "active", "reloading", "inactive", "failed", "activating", "deactivating",
    "maintenance", "refreshing",
})


class CameraUnreadable(Exception):
    """The board answered, but not with a state of its camera unit that this
    code can read. probe_all makes it an internal error: ours, not the board's."""

    def __init__(self, message: str, uptime_s: float | None = None) -> None:
        super().__init__(message)
        self.uptime_s = uptime_s


class SshProbe:
    def __init__(self, cfg: WatchdogConfig) -> None:
        self.cfg = cfg

    def command(self, board: Board) -> list[str]:
        cfg = self.cfg
        return [
            "ssh",
            # -n redirects stdin from /dev/null and, with a remote command,
            # allocates no pty: a pty would list the watchdog among the users
            # logged in to the board.
            "-n",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={int(cfg.ssh_timeout)}",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={cfg.known_hosts}",
            "-o", "IdentitiesOnly=yes",
            "-i", cfg.ssh_key,
            f"{cfg.ssh_user}@{board.ip}",
            REMOTE_COMMAND,
        ]

    def __call__(self, board: Board) -> Observation:
        # The hard timeout is the one that matters: a board on stale NFS
        # handles completes the TCP handshake and then never finishes the SSH
        # banner, so ConnectTimeout alone never fires.
        problem = None
        try:
            proc = subprocess.run(
                self.command(board),
                capture_output=True,
                text=True,
                timeout=self.cfg.ssh_timeout + 10,
            )
        except subprocess.TimeoutExpired as exc:
            # What arrived before the time ran out; bytes, even with text=True.
            stdout = (exc.stdout or b"").decode(errors="replace")
            problem = f"timed out after {self.cfg.ssh_timeout + 10:.0f}s"
        except OSError as exc:
            return _failed(board, f"could not run ssh: {exc}")
        else:
            stdout = proc.stdout
            if proc.returncode != 0:
                problem = _tidy(proc.stderr or proc.stdout) or f"exit {proc.returncode}"
        return parse_output(board, stdout, problem)


def parse_output(board: Board, stdout: str, problem: str | None = None) -> Observation:
    """One board's answer. `problem` is what went wrong with the ssh command.

    Without an uptime the board has not answered, which is the board's failure.
    With one it has, and what is missing after it is not: CameraUnreadable.
    """
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    try:
        uptime_s = float(lines[0].split()[0])
    except IndexError:
        return _failed(board, problem or "no output")
    except ValueError:
        return _failed(board, problem or f"could not read uptime from {lines[0]!r}")
    if problem:
        raise CameraUnreadable(
            f"the board answered, but {CAMERA_UNIT} was not read: {problem}", uptime_s
        )
    try:
        camera, detail = read_camera(lines[1:])
    except CameraUnreadable as exc:
        exc.uptime_s = uptime_s
        raise
    return Observation(
        board=board, ok=True, uptime_s=uptime_s, error=None,
        camera=camera, camera_detail=detail,
    )


def read_camera(lines: list[str]) -> tuple[Camera, str]:
    """The camera's state from `systemctl show`, and the unit's state in words."""
    unit = dict(line.split("=", 1) for line in lines if "=" in line)
    missing = [name for name in CAMERA_PROPERTIES if not unit.get(name)]
    if missing:
        raise CameraUnreadable(
            f"no {', '.join(missing)} of {CAMERA_UNIT} in {_tidy(' '.join(lines))!r}"
        )
    active = unit["ActiveState"]
    if active not in ACTIVE_STATES:
        raise CameraUnreadable(f"{CAMERA_UNIT} has an ActiveState this code does not know: {active!r}")
    detail = (
        f"{CAMERA_UNIT} {active} ({unit['SubState']}), load {unit['LoadState']}, "
        f"result {unit['Result']}, status {unit['ExecMainStatus']}"
    )
    if active == "active":
        return Camera.WORKING, detail
    if unit["LoadState"] == "not-found":
        return Camera.NO_PACKAGE, detail
    # Only once it has ended: while it is being started again the status can
    # still be the one of the run before.
    if active in ("failed", "inactive") and unit["ExecMainStatus"] == NO_CAMERA_STATUS:
        return Camera.NONE, detail
    return Camera.NO_VIDEO, detail


def _failed(
    board: Board, error: str, internal: bool = False, uptime_s: float | None = None
) -> Observation:
    return Observation(
        board=board, ok=False, uptime_s=uptime_s, error=error,
        internal=internal,
    )


def _tidy(text: str) -> str:
    return " ".join(text.split())[:200]


def probe_all(
    probe: Callable[[Board], Observation], boards: Iterable[Board], concurrency: int
) -> list[Observation]:
    """Probe every board in parallel. One board's explosion is that board's
    failure, never the sweep's."""
    boards = list(boards)
    if not boards:
        return []

    def guarded(board: Board) -> Observation:
        try:
            return probe(board)
        except Exception as exc:  # noqa: BLE001 - a probe must never kill the sweep
            # A bug in this process must not read as "the board is dead", which
            # two sweeps later cuts mains power to real hardware. Log the
            # traceback -- the whole point is that this is OUR fault -- and
            # mark it internal so policy.decide refuses to cycle on it.
            log.exception("%s probe raised internally", board)
            return _failed(
                board, f"probe raised: {exc!r}", internal=True,
                uptime_s=getattr(exc, "uptime_s", None),
            )

    with ThreadPoolExecutor(max(1, min(concurrency, len(boards)))) as pool:
        return list(pool.map(guarded, boards))
