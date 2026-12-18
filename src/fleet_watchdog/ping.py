"""Does anything answer a ping at a port's address? The narrow mode's last condition (policy.decide_link).

One echo request, two seconds to answer. iputils ping exits 0 when a reply came, 1 when none did, and 2 for anything
else. Only a clean "none came" counts as no answer: a ping that could not be sent at all (no such program, no
permission, no route) says nothing about the board, and the port is then not judged.
"""

from __future__ import annotations

import subprocess

WAIT_SECONDS = 2


class PingError(Exception):
    """The ping could not be sent, so nothing is known."""


def answers(ip: str, run=subprocess.run) -> bool:
    argv = ["ping", "-n", "-q", "-c", "1", "-W", str(WAIT_SECONDS), ip]
    try:
        proc = run(argv, capture_output=True, text=True, timeout=WAIT_SECONDS + 5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PingError(str(exc)) from exc
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise PingError(f"exit {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:200]}")
