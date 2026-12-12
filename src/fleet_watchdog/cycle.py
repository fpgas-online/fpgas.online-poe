"""One PoE cycle: off, confirmed, thirty seconds of nothing, on, confirmed.

SyncSwitch.cycle_poe is deliberately not used. Its PoeCycleTimeouts.off_timeout
is a deadline for confirming the port went off, not a dwell: _poe_rearm sets
the port off, polls until detect leaves DELIVERING and link drops, then sets it
straight back on. The board would lose power for a second or two. A board that
has hung needs longer than that to actually reset.

SyncSwitch.clear_poe_fault is not used either: when the port does not go off in
time it leaves it off, and its waits cannot be ended by a stop of the service.

Everything up to the "on" always runs to its end. Only the wait for the board
to draw power after it ends early when the service is asked to stop.
"""

from __future__ import annotations

import time
from typing import Callable

from netgear_switch import PoEDetect, SyncSwitch


class CycleError(Exception):
    """A cycle did not reach the state it was supposed to."""


def _detect(sw: SyncSwitch, port: int) -> PoEDetect | None:
    status = next((p for p in sw.get_poe() if p.port == port), None)
    return status.detect if status else None


def _wait_for(
    sw: SyncSwitch,
    port: int,
    wanted: frozenset[PoEDetect],
    timeout: float,
    poll: float,
    sleep: Callable[[float], object],
    clock: Callable[[], float],
    message: str,
    stopping: Callable[[], bool] = lambda: False,
) -> None:
    deadline = clock() + timeout
    while True:
        # One reading that fails is not the end of a cycle with the port off.
        try:
            seen: object = _detect(sw, port)
        except Exception as exc:  # noqa: BLE001 - whatever the reading raised
            seen = f"the switch does not answer: {exc}"
        if seen in wanted or stopping():
            return
        if clock() >= deadline:
            raise CycleError(f"{message} (detect={seen})")
        sleep(poll)


_NOT_SUPPLYING = frozenset(PoEDetect) - {PoEDetect.DELIVERING, PoEDetect.UNKNOWN}


def cycle_port(
    sw: SyncSwitch,
    port: int,
    off_seconds: float,
    *,
    is_off: frozenset[PoEDetect] = _NOT_SUPPLYING,
    is_back: frozenset[PoEDetect] = frozenset({PoEDetect.DELIVERING}),
    on_again: Callable[[], object] = lambda: None,
    sleep: Callable[[float], object] = time.sleep,
    wait: Callable[[float], object] | None = None,
    stopping: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = time.monotonic,
    off_timeout: float = 30.0,
    on_timeout: float = 60.0,
    poll: float = 2.0,
) -> None:
    """Power-cycle one port. Raises CycleError if either transition fails.

    `on_again` is called as soon as the switch reads the port back as on. Until
    then, whatever this raises, the port may be off: the caller switches it on.
    """
    sw.set_poe(port, False)
    _wait_for(
        sw, port, is_off, off_timeout, poll,
        sleep, clock, f"PoE port {port} did not turn off within {off_timeout:.0f}s",
    )
    sleep(off_seconds)
    sw.set_poe(port, True)
    on_again()
    _wait_for(
        sw, port, is_back, on_timeout, poll,
        wait or sleep, clock, f"PoE port {port} did not come back within {on_timeout:.0f}s",
        stopping,
    )


def clear_fault(sw: SyncSwitch, port: int, off_seconds: float = 2.0, **kwargs) -> None:
    """Switch a port off and on so that the switch forgets a PoE fault. An
    empty socket ends in SEARCHING, so that is a success as well."""
    cycle_port(
        sw, port, off_seconds,
        is_off=frozenset({PoEDetect.DISABLED, PoEDetect.SEARCHING}),
        is_back=frozenset({PoEDetect.DELIVERING, PoEDetect.SEARCHING}),
        **kwargs,
    )
