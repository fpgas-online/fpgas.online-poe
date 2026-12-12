"""fpgas-fleet-watchdog: sweep the switch ports and restart the boards that do not work."""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys

from .config import load_config
from .memory import MemoryUnusable, exclusive
from .policy import Observation
from .root import RootUnusable
from .service import Watchdog


def _stub_probe(board):
    return Observation(board=board, ok=True, uptime_s=0.0, error=None)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", required=True, help="path to watchdog.yml")
    ap.add_argument("--once", action="store_true", help="run one sweep and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="decide and log, but cycle nothing")
    ap.add_argument("--verbose", action="store_true", help="log every probe result")
    ap.add_argument("--probe-command", choices=["true"], default=None,
                    help="testing only: treat every board as reachable")
    args = ap.parse_args(argv)
    if args.probe_command and not args.dry_run:
        # It would write every powered port down as a board of ours.
        raise SystemExit("--probe-command needs --dry-run")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stdout,
    )

    try:
        cfg = load_config(args.config)
    except OSError as exc:
        raise SystemExit(f"cannot read {args.config}: {exc}") from exc

    if args.dry_run and not args.once:
        raise SystemExit("--dry-run needs --once")
    probe = _stub_probe if args.probe_command == "true" else None
    try:
        # Only one at a time may act. A dry run acts on nothing, and runs where
        # the service has never made its directory.
        with contextlib.nullcontext() if args.dry_run else exclusive(cfg.state_dir):
            wd = Watchdog(cfg, probe=probe)
            return _once(wd, args.dry_run) if args.once else wd.run()
    except (MemoryUnusable, RootUnusable) as exc:
        raise SystemExit(str(exc)) from exc


def _once(wd: Watchdog, dry_run: bool) -> int:
    if not dry_run:
        wd.stop_on_signals()
    decision = wd.sweep(dry_run=dry_run)
    # A single sweep exits non-zero for the same reasons the daemon would
    # restart itself. Without this, `--once` reports success having found
    # nothing -- which is exactly what a wrong community, an unreachable
    # switch or a dead key produces, and it is the check the role's verify
    # step and the README's pre-enable gate both lean on.
    if decision.unhealthy:
        logging.getLogger("fleet_watchdog").error("sweep is unhealthy: %s", decision.unhealthy)
        return 1
    return 0
