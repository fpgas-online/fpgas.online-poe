"""Is the boards' NFS root being updated, or was it just now?

An update replaces files that the running boards hold open, and every board
starts to refuse our login at once. They are not dead, and they reboot
themselves, one by one. The protocol is nfsroot-watchdog's
(https://github.com/fpgas-online/nfsroot-watchdog): files in the root itself,
which the server writes and every board reads. This reads them as a board does.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

DIRECTORY = "etc/nfsroot-watchdog"
#: An update that has run for longer is stuck (nfsroot-watchdog's LOCK_MAX_AGE).
LOCK_MAX_AGE = 24 * 3600.0
CLOCK_SKEW = 300.0


class RootUnusable(Exception):
    """`nfs_root` is not the directory of a root."""


@dataclass(frozen=True)
class Root:
    # When the root last changed, in seconds since 1970. None: no marker yet.
    generation: float | None = None
    # Why no board may be restarted now, or None.
    hold: str | None = None
    # The hold is itself a fault that somebody has to look at.
    alarm: bool = False
    # Somebody holds the reboots of the whole fleet.
    inhibited: bool = False
    # Whether the root is being updated, or was just now, cannot be told: the
    # lock, the marker or the inhibit file cannot be read, or the marker holds
    # no time. hold and alarm are then set as for any hold, and generation is
    # None. For a reader that must not call this "held" (the site's deploy-hold
    # page says "unknown"); the watchdog does not look at it. A lock that says
    # no time, a stuck lock and a marker from the future are known, so False.
    unreadable: bool = False


def read_root(path: str, now: float, update_hold: float) -> Root:
    # A root has an etc. Its parent has not, and would otherwise look like a
    # root that was never updated, with none of the protection below.
    if not os.path.isdir(os.path.join(path, "etc")):
        raise RootUnusable(
            f"nfs_root: {path} is not the directory of the boards' root (it has no etc directory)"
        )
    # The lock first: the server writes the marker before it takes the lock away.
    try:
        lock = _first_line(path, "update.lock")
    except OSError as exc:
        return Root(hold=f"cannot tell whether the boards' root is being updated: {exc}", alarm=True, unreadable=True)
    if lock is not None:
        since = _epoch(lock)
        stuck = since is None or now - since > LOCK_MAX_AGE
        hold = f"the boards' root is being updated ({lock or 'an empty lock'})"
        if since is None:
            hold += ", and its lock does not say since when"
        elif stuck:
            hold += ", which has not ended for more than 24 hours: the update is stuck"
        return Root(hold=hold, alarm=stuck)

    try:
        marker = _first_line(path, "generation")
        inhibited = os.path.lexists(os.path.join(path, DIRECTORY, "inhibit"))
    except OSError as exc:
        return Root(hold=f"cannot tell when the boards' root was updated: {exc}", alarm=True, unreadable=True)
    if marker is None:
        return Root(inhibited=inhibited)
    generation = _epoch(marker)
    if generation is None:
        return Root(
            hold=f"cannot tell when the boards' root was updated: its marker says {marker!r}", alarm=True, unreadable=True
        )
    until = generation + update_hold
    hold = None
    # By the server's own clock, so a marker from the future is a wrong one.
    ahead = generation - now > CLOCK_SKEW
    if now < until:
        hold = (
            f"the boards' root was updated ({marker}); until "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(until))} the boards reboot themselves"
        )
        if ahead:
            hold += ". That time has not come yet: the marker or this host's clock is wrong"
    return Root(generation=generation, hold=hold, alarm=ahead, inhibited=inhibited)


def _first_line(root: str, name: str) -> str | None:
    """None only if there is no such file: one that cannot be read is there."""
    try:
        with open(os.path.join(root, DIRECTORY, name), encoding="utf-8", errors="replace") as f:
            return f.readline().strip()
    except FileNotFoundError:
        return None


def _epoch(line: str) -> float | None:
    """The time a line of the protocol starts with."""
    first = line.split(" ", 1)[0]
    return float(first) if first.isascii() and first.isdigit() else None
