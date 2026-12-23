"""The "on" that a power cycle owes its port, kept where a process that outlives the web worker finds it.

A Reset (the /toggle view) or the site's own cycle (views.cycle_port) switches a port off and then on. If the process
doing it dies in between (a gunicorn restart, an OOM kill), nothing else would switch the port back on: the fleet
watchdog by design never re-enables a port that is off. So before the off is sent, the cycle writes a record of the
on it owes, in the shared store of the ports' holds (SNMP_SWITCH_RATE_LIMIT_CACHE: redis on a gateway, outliving every
web worker), and removes it once its own on is confirmed.

The switch poller (manage.py switch_poller, its own systemd unit) is the finisher: on each poll it calls finish(),
which switches on the port of a record whose cycle should have finished FINISH_AFTER seconds ago. It reads the port
first: a port that is already on only loses its record. A record more than GIVE_UP_AFTER past its time is abandoned,
loudly, and the port is left as it is.

What keeps the finisher from doing harm:

- only a cycle writes a record, and every deliberate /power request removes the port's record before it acts, so a
  record that exists is a cycle's own on, still owed, that nobody has overridden through poe;
- one lock per port (LOCK_SECONDS, renewed before each switch) is held by the cycle from before its off until its
  on is done, by a /power while it switches, and by the finisher while it switches; whoever holds it reads the
  record again, and the one that switches on removes it. So there is one on, and a finisher running during a live
  cycle does nothing;
- a person who switches a port off outside poe (the switch's own pages, an SNMP tool) within GIVE_UP_AFTER of a cycle
  that died is the one case the finisher cannot tell apart: such a port is switched on again. That is an accepted
  limit (23 Dec 2026): it needs both a cycle that died and an off at the switch itself within those 15 minutes;
- the fleet watchdog's own cycle (fleet_watchdog.cycle) writes no record and does its own on. If it cuts a port that
  still has a dead cycle's record, the finisher may switch that port on before the watchdog does, which only
  shortens the watchdog's off.
"""

import logging
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from django.conf import settings
from django.core.cache import caches

from snmp_switch.switches import PoeConfigError

log = logging.getLogger(__name__)

# Seconds past a record's `due` before the finisher acts: the cycle's own on, with its tries, comes first.
FINISH_AFTER = 15
# Seconds past `due` after which a record is abandoned rather than acted on: the site's own bound for a board to come
# back after a restart (fpgas.online-site, fleet/services.py RESTART_WITHIN, 15 min). Past it the site has already
# taken the board for one that did not restart, and a port switched on that late would surprise more than help.
GIVE_UP_AFTER = 15 * 60
# How long the per-port lock lasts if its holder dies without giving it back. Its holder renews it (Lock.keep) before
# each switch. A switch that does not answer fails a LibraryPort.set in about 20 s (the library's default client: 10 s,
# one retry), well inside it. A switch that answers each request only on its retry can make one set (a read, the SET,
# a read, then our own read; each read up to three walks) outlast it: the holder then logs that its lock ran out,
# and the finisher may send a second, harmless on, with a board page line that says the cycle's own on did not come.
# Neither removes the other's lock. Longer would keep /power refused that long after a holder that died.
LOCK_SECONDS = 90
# What a request that finds the port's lock held is told to wait: a cycle or a finisher's on takes a second or two.
BUSY_RETRY_SECONDS = 5
# A record is kept this much longer than GIVE_UP_AFTER, so the finisher still sees it to abandon it.
KEEP_AFTER_GIVE_UP = 3600
# How long the record of a finished cycle ({"off_at", "on_at", "by", "why", "id"}: finished(), last_cycle()) is kept
# after its on: longer than a board takes to boot and be checked, so a page loaded during that time can say when the
# power came back and who switched it on.
KEEP_FINISHED = 15 * 60
# Who switched a port on again, in a finished cycle's "by" and a board page message's power["by"]: the Reset's (or a
# cycle's) own on, the site's power cycle (views.cycle_port), the switch poller, or by hand (leave_off.switch_on).
BY_RESET, BY_CYCLE, BY_POLLER, BY_HAND = "reset", "cycle", "poller", "hand"


def _store():
    alias = getattr(settings, "SNMP_SWITCH_RATE_LIMIT_CACHE", None)
    if not alias:
        raise PoeConfigError(
            "PoE control is refused: this site has no shared store for the ports' holds "
            "(SNMP_SWITCH_RATE_LIMIT_CACHE is not set)")
    return caches[alias]


def _where(ref):
    return f"{'legacy' if ref.switch is None else ref.switch}:{ref.port}"


def record_key(ref):
    return f"snmp_switch:owed-on:{_where(ref)}"


def lock_key(ref):
    return f"snmp_switch:owed-on-lock:{_where(ref)}"


def finished_key(ref):
    return f"snmp_switch:finished:{_where(ref)}"


def _refused(e):
    return PoeConfigError("PoE control is refused: the store of the ports' holds is not answering")


def record(ref, off_seconds, by):
    """Record that a cycle owes `ref` an on `off_seconds` from now, and return the record ({"due", "by", "id",
    "off_at"}). `by` says which cycle, for the log; `id` tells this cycle's record from a later one; `off_at` is None
    until the switch confirms the off (reschedule). Removes the port's finished cycle (finished()) first: a page must
    not say "switched on again" beside an on that is owed. Raises when the store cannot do either: a cycle must not
    switch a port off with nothing to switch it back on, nor beside an earlier cycle's end."""
    rec = {"due": time.time() + off_seconds, "by": by, "id": uuid.uuid4().hex, "off_at": None}
    try:
        store = _store()
        store.delete(finished_key(ref))
        store.set(record_key(ref), rec, timeout=off_seconds + GIVE_UP_AFTER + KEEP_AFTER_GIVE_UP)
    except PoeConfigError:
        raise
    except Exception as e:
        log.exception("%s: the on that a power cycle owes could not be recorded", ref)
        raise _refused(e) from e
    return rec


def reschedule(ref, rec, due, off_at):
    """Move `rec` (this cycle's record) to `due`, and note `off_at`, when the switch confirmed the off: the off was
    confirmed later than the record was written. A store that does not answer is logged: the record then stays at its
    earlier time, without its off_at, and only the switch poller's on (at its time + FINISH_AFTER) comes sooner."""
    moved = dict(rec, due=due, off_at=off_at)
    try:
        _store().set(record_key(ref), moved, timeout=max(0, due - time.time()) + GIVE_UP_AFTER + KEEP_AFTER_GIVE_UP)
    except Exception:
        log.exception("%s: the record of an owed on could not be moved to its time", ref)
    return moved


def clear(ref):
    """Remove `ref`'s record: its on is done, or a person decided the port's power through /power. A store that does
    not answer is logged: the record then stays, and the finisher, which reads the port first, removes it."""
    try:
        _store().delete(record_key(ref))
    except Exception:
        log.exception("%s: the record of an owed on could not be removed", ref)


def owed(ref):
    """The record for `ref` ({"due", "by", "id", "off_at"}), or None. PoeConfigError when the store does not
    answer."""
    try:
        return _store().get(record_key(ref))
    except PoeConfigError:
        raise  # no store configured: its own words
    except Exception as e:
        log.exception("%s: the record of an owed on could not be read", ref)
        raise _refused(e) from e


def finished(ref, rec, on_at, by):
    """Keep, for KEEP_FINISHED, that the cycle of `rec` (its owed record) ended with the switch confirming its on at
    `on_at`, switched on by `by` (BY_RESET, BY_CYCLE, BY_POLLER or BY_HAND). Only called once the switch confirmed the
    on: an on that did not happen is never kept. A store that does not answer is logged: a page then says nothing of
    the on, which is never untrue."""
    kept = {"off_at": rec.get("off_at"), "on_at": on_at, "by": by, "why": rec["by"], "id": rec["id"]}
    try:
        _store().set(finished_key(ref), kept, timeout=KEEP_FINISHED)
    except Exception:
        log.exception("%s: the end of a power cycle could not be kept", ref)


def forget_finished(ref):
    """Remove `ref`'s finished cycle: a person decided the port's power (a /power request past its hold and lock, or
    switch_on with no owed on). A store that does not answer is logged."""
    try:
        _store().delete(finished_key(ref))
    except Exception:
        log.exception("%s: the end of a power cycle could not be removed", ref)


def last_cycle(ref):
    """The cycle of `ref` that ended within KEEP_FINISHED with the switch confirming its on: {"off_at" (None when the
    switch never confirmed its off), "on_at", "by" (BY_RESET, BY_CYCLE, BY_POLLER or BY_HAND), "why", "id"}, times in
    seconds since the epoch; None when there is none. PoeConfigError when the store does not answer."""
    try:
        return _store().get(finished_key(ref))
    except PoeConfigError:
        raise  # no store configured: its own words
    except Exception as e:
        log.exception("%s: the end of a power cycle could not be read", ref)
        raise _refused(e) from e


class Lock:
    """A port's lock, as lock() gives it: true when taken. Only its holder's token gives it back or renews it, so a
    holder whose lock ran out never removes the next holder's."""

    def __init__(self, store, ref, token):
        self.store, self.ref, self.token = store, ref, token

    def __bool__(self):
        return self.token is not None

    def keep(self):
        """Renew the lock for LOCK_SECONDS before the next switch. A lock that is no longer ours is logged: it ran out
        while a switch was slower than LOCK_SECONDS, and someone else may be switching the port."""
        if self.token is None:
            return
        try:
            if self.store.get(lock_key(self.ref)) == self.token:
                self.store.touch(lock_key(self.ref), LOCK_SECONDS)
                return
        except Exception:
            log.exception("%s: the owed-on lock could not be renewed", self.ref)
            return
        log.error("%s: the owed-on lock ran out before its holder was done: someone else may switch the port",
                  self.ref)

    def give_back(self):
        if self.token is None:
            return
        try:
            # read and delete are two steps: a lock that runs out between them is the only one removed by mistake
            if self.store.get(lock_key(self.ref)) == self.token:
                self.store.delete(lock_key(self.ref))
        except Exception:
            log.exception("%s: the owed-on lock could not be given back; it runs out in %d s", self.ref, LOCK_SECONDS)


def take(ref):
    """Try to take `ref`'s lock: a Lock, false when not taken (someone else is switching). The caller gives it back
    (Lock.give_back); lock() does that for a block."""
    store = _store()
    token = uuid.uuid4().hex
    try:
        taken = bool(store.add(lock_key(ref), token, timeout=LOCK_SECONDS))
    except Exception as e:
        log.exception("%s: the owed-on lock could not be taken", ref)
        raise PoeConfigError("PoE control is refused: the store of the ports' holds is not answering") from e
    return Lock(store, ref, token if taken else None)


@contextmanager
def lock(ref):
    """Hold `ref`'s lock while the block runs; yields a Lock, false when not taken: someone else is switching."""
    held = take(ref)
    try:
        yield held
    finally:
        held.give_back()


ABANDONED_LINE = "snmp: the port may still be off: a power cycle's own on never came; press Reset"


def finish(refs, open_port, tell, now=None, keepalive=None):
    """The finisher's work for one poll: for each port of `refs` with a record whose cycle should have finished,
    switch it on (or remove the record of a port already on), or abandon a record past GIVE_UP_AFTER.

    `open_port(ref)` gives the port (state(), set(on)), through clients with short timeouts; `tell(ref, line,
    power=None)` puts a line in the board page's status log, with its `power` data (views.tell_board_page); `keepalive()`, when given, is called after each port with a record (the
    poller's systemd watchdog). A port that cannot be read or switched, or a record that cannot be used, is logged and tried
    again on the next poll; the other ports are not held up. Returns what was done, as
    [(ref, "on" | "was-on" | "abandoned")]."""
    store = _store()
    refs = list(refs)
    found = store.get_many([record_key(r) for r in refs])
    done = []
    for ref in refs:
        rec = found.get(record_key(ref))
        if rec is None:
            continue
        try:
            outcome = _finish_one(ref, rec, open_port, tell, time.time() if now is None else now)
        except Exception:
            log.exception("%s: the owed on of a power cycle could not be finished; tried again next poll", ref)
            outcome = None
        if outcome is not None:
            done.append((ref, outcome))
        if keepalive is not None:
            keepalive()  # after each port with a record: a switch that does not answer costs seconds a port
    return done


def _finish_one(ref, rec, open_port, tell, t):
    if t - rec["due"] < FINISH_AFTER:
        return None
    with lock(ref) as held:
        if not held:
            return None  # the cycle itself, a /power, or another finisher is switching it: the next poll looks again
        rec = owed(ref)  # the holder before us may have finished it, or a new cycle written its own
        if rec is None or t - rec["due"] < FINISH_AFTER:
            return None
        abandon = t - rec["due"] > GIVE_UP_AFTER
        try:
            port = open_port(ref)
            state = port.state()
        except Exception:
            if not abandon:
                log.exception("%s: reading the port a power cycle (%s) left off failed; tried again next poll",
                              ref, rec["by"])
                return None
            log.exception("%s: reading the port failed", ref)
            state = None
        if state == "on":
            clear(ref)
            log.info("%s: the port a power cycle (%s) owed an on was already on", ref, rec["by"])
            return "was-on"
        if abandon:
            log.error("%s: the on that a power cycle (%s) owed since %s never came, and it is past %d min: "
                      "the port is left as it is (%s)", ref, rec["by"], _at(rec["due"]), GIVE_UP_AFTER // 60,
                      "off" if state == "off" else "its state not known")
            clear(ref)
            tell(ref, ABANDONED_LINE)
            return "abandoned"
        try:
            on = port.set(True)
        except Exception:
            log.exception("%s: switching on the port a power cycle (%s) left off failed; tried again next poll",
                          ref, rec["by"])
            return None
        if on != "on":
            log.error("%s: the switch answered %r to switching on the port a power cycle (%s) left off; "
                      "tried again next poll", ref, on, rec["by"])
            return None
        on_at = now()
        clear(ref)
        finished(ref, rec, on_at, BY_POLLER)
        log.warning("%s: switched on by the switch poller: the power cycle (%s) owed it an on since %s and did "
                    "not finish", ref, rec["by"], _at(rec["due"]))
        tell(ref, f"snmp: set power on at {clock(on_at)}, by the switch poller: the power cycle's own on "
                  f"did not come", power=on_power(on_at, BY_POLLER))
        return "on"


def _at(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def now():
    """The time (time.time()), for the views: their tests replace their `time` with one that only sleeps."""
    return time.time()


# A board page message's `power` (views.tell_board_page): what happened to the port's power, as data, so a page need
# not read the line's words or use its own clock. Times in seconds since the epoch.
def off_power(at, due=None):
    """The off the switch confirmed at `at`; `due`, when an on is owed at a time (a timed cycle)."""
    return {"event": "off", "at": at} if due is None else {"event": "off", "at": at, "due": due}


def on_power(at, by):
    """The on the switch confirmed at `at`, switched on by `by` (BY_RESET, BY_CYCLE, BY_POLLER or BY_HAND)."""
    return {"event": "on", "at": at, "by": by}


def on_failed_power(at):
    """An on the switch did not confirm, by `at`."""
    return {"event": "on-failed", "at": at}


def clock(epoch=None):
    """A time for a board page's status log, "HH:MM:SS UTC": the page gives every clock in UTC, whatever the gateway's
    own zone."""
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc).strftime("%H:%M:%S UTC")


# --- the finisher's own liveness -------------------------------------------------------------------------------------

POLLER_KEY = "snmp_switch:poller:finished"
# How long the stamp outlives the poll that wrote it: far longer than any age a caller asks about, so that a stamp that
# has gone means the store lost it (or no poller ever ran), not that the poller is slow.
POLLER_STAMP_SECONDS = 3600


def stamp_poller(refs, t=None):
    """Note that the switch poller has just finished the owed ons of a poll (finish() returned) for the ports `refs`:
    the ones it switches on. A store that does not answer is logged: the poller goes on polling, and poller_alive()
    then answers False."""
    try:
        _store().set(POLLER_KEY, {"at": time.time() if t is None else t, "ports": sorted({_where(r) for r in refs})},
                     timeout=POLLER_STAMP_SECONDS)
    except Exception:
        log.exception("the switch poller's stamp could not be written")


def poller_alive(max_age, ref=None):
    """Whether the switch poller finished the owed ons of a poll within the last `max_age` seconds, and, given `ref`,
    whether that port was among the ports it covered: whether an on `ref` is owed now would be switched on. The
    poller reads the switches file once, at its start, so a port the file gained since is not covered. Raises
    PoeConfigError when the store cannot be asked."""
    try:
        stamp = _store().get(POLLER_KEY)
    except PoeConfigError:
        raise
    except Exception as e:
        log.exception("the switch poller's stamp could not be read")
        raise PoeConfigError("PoE control is refused: the store of the ports' holds is not answering") from e
    if not isinstance(stamp, dict) or not isinstance(stamp.get("at"), (int, float)):
        return False
    if not 0 <= time.time() - stamp["at"] <= max_age:
        return False
    return ref is None or _where(ref) in stamp.get("ports", ())
