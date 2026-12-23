import asyncio
import functools
import json
import logging
import threading
import time
import unicodedata
from datetime import datetime

from asgiref.sync import async_to_sync

# so we can send the browser a message when the power goes off and on:
# tangle up this code with the django-connect web socket code :(
from channels.layers import get_channel_layer
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from netgear_switch.errors import NetgearSwitchError

from snmp_switch import owed
from snmp_switch.policy import (
    finisher_runs,
    hold_after,
    port_policy,
    release_toggle_claim,
    seconds_until_toggle_allowed,
)
from snmp_switch.release import start_release
from snmp_switch.switches import (
    PoeConfigError,
    PoeNotABoardPort,
    PoeRequestError,
    PoeSwitchError,
    open_port,
    requested_port,
)
from switch_setup.plan import hostname

log = logging.getLogger(__name__)

# Switching a port back on is tried this many times, this long apart, before
# the view gives up and says the port may be off.
ON_ATTEMPTS = 3
ON_RETRY_SECONDS = 1
# How long a Reset holds the port's power off where no switch poller finishes an owed on (policy.finisher_runs);
# where one does, it is hold_after(False), SNMP_SWITCH_ON_AFTER_OFF (10 s by default), and the on comes after the
# answer.
OFF_SECONDS = .5

# The longest a line for a board page may take. Telling the page is not part of the switch's work: it is bounded so
# that a channel layer that does not answer cannot hold up an answer, a claim or a lease.
BOARD_PAGE_SECONDS = 2


# What a visitor is told when the switch library failed: its own text can carry the switch's management address.
SWITCH_FAILED = 'switch: the switch did not answer, or refused the request; the detail is in the site\'s log'


def not_a_board(ref):
    return JsonResponse(
        {'error': f'{ref} is not a board this site offers; nothing was sent to the switch'}, status=403)


def cross_site(request):
    """Why `request` may not switch a port, or "" when it may. The views are csrf_exempt and the pages have no login,
    so a page on another site could otherwise POST here from a visitor's browser and leave a board powered off. A
    browser's own fetch from our pages sends JSON and Sec-Fetch-Site: same-origin; a direct call from a tool on the
    host sends no Sec-Fetch-Site. A cross-site form or text/plain POST has neither JSON nor a same-origin fetch
    site, so it is refused before anything is read."""
    if request.content_type != "application/json":
        return "expected Content-Type: application/json"
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None and site != "same-origin":
        return f"refused a {site} request: PoE is switched only from this site's own pages"
    return ""


def poe_view(fn=None, *, with_request=False):
    """Decode the JSON body, work out the switch port it names, refuse a
    port that cannot be a board's (a trunk, an uplink, a port outside the
    switch's access ports), and ask the site whether that port is a board it
    offers (snmp_switch.policy) before the view does anything. The ways that can go wrong are JSON errors, not a
    bare 500: a bad request is a 400, a port the site does not offer a 403,
    an unconfigured service a 503, a switch that will not answer a 502.

    A cross-site request (cross_site) is refused first, with a 403, before
    anything is read. Then the site's policy is looked up, so a project that
    has none refuses every request, whatever it says.

    A view is called as ``fn(ref)``. One that also needs the request (its
    client address and user agent) and the decoded body (more fields than the
    port) is declared ``@poe_view(with_request=True)`` and called as
    ``fn(ref, request, body)``; the views declared plain are unchanged."""
    if fn is None:
        return functools.partial(poe_view, with_request=with_request)

    @csrf_exempt
    @require_POST
    @functools.wraps(fn)
    def wrapper(request):
        refused = cross_site(request)
        if refused:
            return JsonResponse({'error': f'{refused}; nothing was sent to the switch'}, status=403)
        try:
            allowed = port_policy()
            try:
                body = json.loads(request.body)
            except (ValueError, RecursionError):  # RecursionError: nested too deeply to read
                raise PoeRequestError('expected a JSON body {"port": ..., "switch": ...}') from None
            ref = requested_port(body)
            if not allowed(request, ref.switch, ref.port):
                return not_a_board(ref)
            return fn(ref, request, body) if with_request else fn(ref)
        except PoeNotABoardPort as e:
            return not_a_board(e.args[0])
        except PoeRequestError as e:
            return JsonResponse({'error': str(e)}, status=400)
        except PoeConfigError as e:
            return JsonResponse({'error': str(e)}, status=503)
        except PoeSwitchError as e:
            log.exception("the switch could not do what was asked")  # the cause is the exception's chain
            return JsonResponse({'error': str(e)}, status=502)
        except NetgearSwitchError:
            log.exception("the switch library failed")  # its text can name the switch's address: not for a visitor
            return JsonResponse({'error': SWITCH_FAILED}, status=502)

    return wrapper


def _tell(ref, lines):
    """The board page's lines of a cycle, (line, power) each, in order."""
    for line, power in lines:
        if power is None:
            tell_board_page(ref, line)
        else:
            tell_board_page(ref, line, power=power)


def _who(why):
    """(owed.BY_RESET or BY_CYCLE, the words a board page is told) for the cycle of `why`: a Reset has none."""
    return (owed.BY_CYCLE, f"the site's power cycle ({why})") if why else (owed.BY_RESET, "the Reset")


def board_group(ref):
    """The channel group the board page of `ref`'s port listens on: pistat_<the Pi's hostname> (pi-sw2-p46) on the
    per-port-VLAN switches, pistat_pi<port> on the legacy single switch, whose pages are named by port alone."""
    if ref.switch is None:
        return f"pistat_pi{ref.port}"
    return f"pistat_{hostname(ref.switch, ref.port)}"


def notify_dcws(ref, gs, state, what="power"):
    """One "snmp: <gs> <what> <state>" line ("snmp: set power off", "snmp: set link disabled") in the status log of
    the board page for `ref`."""
    tell_board_page(ref, f"snmp: {gs} {what} {state}")


def tell_board_page(ref, line, power=None):
    """One line in the status log of the board page for `ref`, with `power` (owed.off_power, on_power,
    on_failed_power): what the line says happened to the port's power, as data, in the message's "power". A line that
    cannot be sent (no channel layer, one that fails or does not answer in BOARD_PAGE_SECONDS) is logged and changes
    nothing else: callers send these once the switch is done."""
    message = {"type": "stat.message", "message": line}
    if power is not None:
        message["power"] = power

    async def send():
        await asyncio.wait_for(get_channel_layer().group_send(board_group(ref), message), BOARD_PAGE_SECONDS)

    try:
        async_to_sync(send)()
    except Exception:
        log.exception("%s: the board page could not be told %r", ref, line)


def release_lease(ref, cause):
    """Release the port's DHCP leases in the background (snmp_switch.release); per-port-VLAN switches only."""
    if ref.switch is not None:
        start_release(ref.switch, ref.port, cause)


@poe_view
def status(ref):
    # get_state (it's a getter yo.)

    # no status-log line: every viewer of the board would get one for each page load
    try:
        return JsonResponse({'state': open_port(ref).state()})
    except (NetgearSwitchError, PoeConfigError, PoeSwitchError):
        raise  # poe_view answers these
    except Exception:
        log.exception("%s: reading the state failed", ref)
        return JsonResponse({'error': f'switch: {ref} could not be read; its power state is not known'}, status=502)


# What a 429's body says in "reason": the hold after a switch, or a port being switched at this moment (its lock).
HELD, LOCKED = "held", "locked"


def too_soon(error, wait, reason):
    """The 429 answer: {"error", "reason"} and Retry-After."""
    response = JsonResponse({'error': error, 'reason': reason}, status=429)
    response['Retry-After'] = str(wait)
    return response


class CycleHeld(Exception):
    """The port was switched a moment ago (reason HELD) or is being switched (LOCKED); `wait` is the seconds until it
    may be again. Nothing was sent."""

    def __init__(self, ref, wait, reason=HELD):
        why = "is being switched at this moment" if reason == LOCKED else "was switched a moment ago"
        super().__init__(f'{ref} {why}; try again in {wait} seconds. Nothing was sent to the switch')
        self.wait, self.reason = wait, reason


class CycleFailed(Exception):
    """The switch did not confirm the power cycle. The message says what is known; the port's hold was given back."""


def cycle_port(switch, port, why):
    """Power cycle an access port for the site's own code, which has no request: ["off", "on"]. `switch` is the
    switch's index (None: the legacy single switch). `why` goes to the log and to the board page's status log. The
    port is bound and held as it is for a request (PoeNotABoardPort, CycleHeld), and the failures are the same
    (CycleFailed, PoeConfigError, NetgearSwitchError); the site's policy is not asked, as the site is the caller."""
    ref = requested_port({"port": port} if switch is None else {"port": port, "switch": switch})
    try:
        done = _cycle(ref, why)
    except Exception as e:
        log.warning("poe cycle %s why=%s result=error %s", ref, why, e)
        raise
    log.info("poe cycle %s why=%s result=%s", ref, why, done)
    return done


@poe_view
def toggle(ref):
    try:
        return JsonResponse({str(ref.port): _cycle(ref, later=finisher_runs())})
    except CycleHeld as e:
        return too_soon(str(e), e.wait, e.reason)
    except CycleFailed as e:
        return JsonResponse({'error': str(e)}, status=502)


def _cycle(ref, why="", later=False):
    """Turn the port off and on again: ["off", "on"]. A cycle ends on, so it holds the port as a switch on does, from
    the end of its off. Where a switch poller finishes an owed on (policy.finisher_runs) the off lasts
    hold_after(False). With `later` (a Reset there), once the switch confirmed the off the on is left to a thread of
    this process and the answer is ["off", "pending"]: the request does not wait out the off."""
    finisher = finisher_runs()
    off_seconds = hold_after(False) if finisher else OFF_SECONDS
    poe = open_port(ref)  # the configuration is complete before anything is claimed (PoeConfigError)
    wait = seconds_until_toggle_allowed(ref, leaves_on=True, before=off_seconds if finisher else 0)
    if wait:
        raise CycleHeld(ref, wait)

    # Nothing but the switch may come between the off and the on tries: the board page is told at the end.
    lines = [(f"snmp: power cycle: {why}", None)] if why else []
    by, words = _who(why)

    # The on this cycle owes is recorded before the off, under the port's lock, so that if this process dies in
    # between, the switch poller switches the port on (snmp_switch.owed). The lock keeps the poller out while this
    # cycle switches.
    held = None
    try:
        held = owed.take(ref)
        if not held:
            # the switch poller, or a person's /power, is switching this port
            raise CycleHeld(ref, owed.BUSY_RETRY_SECONDS, LOCKED)
        rec = owed.record(ref, off_seconds, why or "reset")
    except Exception:
        if held is not None:
            held.give_back()
        release_toggle_claim(ref)  # nothing was sent to the switch: the claim goes back
        raise

    off_taken = False
    try:
        if later:
            off, off_failed, off_taken, off_at = _off(ref, poe, lines, held.keep, finisher, off_seconds)
            if off_taken:
                # The off lasts off_seconds from the switch's answer, however long that took: the record, the page's
                # line, the thread and the switch poller all count from it.
                rec = owed.reschedule(ref, rec, off_at + off_seconds, off_at)
                held.give_back()  # the on is due in off_seconds: the thread takes the lock again then
                release_lease(ref, "power-cycle")  # the board lost power: it takes its address afresh as it boots
                _tell(ref, lines)
                _later(functools.partial(_on_later, ref, poe, rec, why))
                return [off, "pending"]
            # the switch did not take the off: the on is sent at once, as without `later`
            on, on_failed, on_at = _on(ref, poe, lines, held.keep, finisher, by, words)
        else:
            moved = []  # the record, once moved to the off the switch confirmed

            def off_done(at):
                moved.append(owed.reschedule(ref, rec, at + off_seconds, at))
            off, off_failed, off_taken, on, on_failed, on_at = _off_and_on(
                ref, poe, lines, held.keep, off_seconds, finisher, by, words, off_done)
            rec = moved[-1] if moved else rec
        if not on_failed:
            owed.clear(ref)  # a port the switch confirmed on owes nothing; one that may be off keeps its record
            if off_taken or off_failed:  # a cut that happened, or may have: one the switch refused is no cycle
                owed.finished(ref, rec, on_at, by)
    finally:
        if not (later and off_taken):
            held.give_back()

    try:
        if off_taken:
            # the switch confirmed the port off, so the board lost power (whether or not "on" is confirmed below): its
            # lease goes, and it takes the address afresh as it boots
            release_lease(ref, "power-cycle")

        if on_failed:
            # no power cycle to protect, and someone has to be able to switch
            # the port back on: the next Reset must not be told to wait
            release_toggle_claim(ref)
            raise CycleFailed(
                f'switch: {ref} was switched off and the switch did not confirm switching it back on. '
                f'The port may be off: press Reset again, it can be tried again at once' if off_taken else
                f'switch: the switch confirmed neither switching {ref} off nor switching it back on, so its '
                f'power state is not known. The port may be off: press Reset again, it can be tried again at once')
        if not off_taken:
            release_toggle_claim(ref)
            raise CycleFailed(
                # an off without an answer may have been carried out all the same
                (f'switch: the switch did not confirm switching {ref} off: the board may or may not have restarted'
                 if off_failed else
                 f'switch: the switch did not switch {ref} off, so nothing was reset') +
                '; the port is on. Reset can be pressed again at once')
    finally:
        _tell(ref, lines)

    return [off, on]


def _later(fn):
    """Run `fn` in a thread of this process that is not a daemon: an interpreter that stops waits for it, so a worker
    that is restarted gently still switches the port on. One that is killed leaves the on to the switch poller."""
    thread = threading.Thread(target=fn, name="poe-on-later", daemon=False)
    thread.start()
    return thread


def _on_later(ref, poe, rec, why):
    """The on of a Reset that answered ["off", "pending"], at its time. It is done only if the port still owes this
    cycle's on: a /power since, or the switch poller, has decided it otherwise."""
    try:
        time.sleep(max(0.0, rec["due"] - owed.now()))
        with owed.lock(ref) as held:
            if not held:
                log.warning("%s: the on of the power cycle (%s) is left to whoever holds the port's lock", ref,
                            rec["by"])
                return
            now_owed = owed.owed(ref)
            if now_owed is None or now_owed.get("id") != rec["id"]:
                log.info("%s: the on of the power cycle (%s) is no longer owed: not sent", ref, rec["by"])
                return
            lines = []
            by, words = _who(why)
            on, on_failed, on_at = _on(ref, poe, lines, held.keep, True, by, words)
            if not on_failed:
                owed.clear(ref)
                owed.finished(ref, now_owed, on_at, by)
        if on_failed:
            # someone has to be able to switch the port back on: the next Reset must not be told to wait. The record
            # stays: the switch poller switches the port on once it is FINISH_AFTER late.
            release_toggle_claim(ref)
        log.info("poe cycle %s why=%s result=%s", ref, why or "reset", ["off", on])
        _tell(ref, lines)
    except Exception:
        log.exception("%s: the on of the power cycle (%s) failed; the switch poller switches the port on", ref,
                      rec["by"])


clock = owed.clock  # "HH:MM:SS UTC", as the board page gives every clock


def _off_and_on(ref, poe, lines, keep, off_seconds=OFF_SECONDS, timed=False, by=owed.BY_RESET, words="the Reset",
                off_done=None):
    """Switch `ref` off, wait `off_seconds` when the switch answered, and switch it on (ON_ATTEMPTS tries). Returns
    (off, off_failed, off_taken, on, on_failed, on_at); appends the board page's lines to `lines` (`timed`: with the
    clock time of each switch; `by` and `words`: who switches it on, as _on). `keep()` is called before each switch: it
    renews the port's lock (snmp_switch.owed). `off_done(at)`, when given, is called once the switch confirmed the
    off, before the wait: the record of the owed on is moved to it there."""
    off, off_failed, off_taken, off_at = _off(ref, poe, lines, keep, timed, off_seconds)
    if off_taken and off_done is not None:
        off_done(off_at)
    if not off_failed:
        time.sleep(off_seconds)
    on, on_failed, on_at = _on(ref, poe, lines, keep, timed, by, words)
    return off, off_failed, off_taken, on, on_failed, on_at


def _off(ref, poe, lines, keep, timed=False, off_seconds=OFF_SECONDS):
    """Switch `ref` off: (off, off_failed, off_taken, at), `at` being when the switch answered. If the switch did not
    take it, the port is most likely still on, but that is not known: either way the caller still sends the on."""
    keep()
    try:
        off = poe.set(False)
    except Exception:
        log.exception("%s: switching off failed", ref)
        return None, True, False, owed.now()
    at = owed.now()
    if timed and off == "off":
        lines.append((f"snmp: set power off at {clock(at)}; on due at {clock(at + off_seconds)}",
                      owed.off_power(at, at + off_seconds)))
    else:
        lines.append((f"snmp: set power {off}", owed.off_power(at) if off == "off" else None))
    return off, False, off == "off", at


def _on(ref, poe, lines, keep, timed=False, by=owed.BY_RESET, words="the Reset"):
    """Switch `ref` on, and not left at one try: a port switched off must not stay off because one answer from the
    switch went missing. (on, on_failed, at): `at` is when the switch answered the last try. Appends the board page's
    line, saying who switched it on (`words`; `by` in its data), or that the switch did not confirm it (`timed`: with
    the clock time, and that the switch poller tries again)."""
    on, on_failed = None, True
    for attempt in range(ON_ATTEMPTS):
        if attempt:
            time.sleep(ON_RETRY_SECONDS)
        keep()
        try:
            on = poe.set(True)
        except Exception:
            log.exception("%s: switching on failed (try %d of %d)", ref, attempt + 1, ON_ATTEMPTS)
            on = None
        else:
            on_failed = on != "on"  # None (a port the switch does not list) is not on
            if on_failed:
                log.error("%s: the switch answered %r to switching on (try %d of %d)", ref, on, attempt + 1,
                          ON_ATTEMPTS)
        if not on_failed:
            break
    at = owed.now()
    if not on_failed:
        lines.append((f"snmp: set power on at {clock(at)}, by {words}" if timed else f"snmp: set power on, by {words}",
                      owed.on_power(at, by)))
    elif timed:
        lines.append((f"snmp: the switch did not confirm switching the power back on at {clock(at)}; the switch "
                      f"poller tries again", owed.on_failed_power(at)))
    else:
        lines.append(("snmp: the switch did not confirm switching the power back on", owed.on_failed_power(at)))
    return on, on_failed, at


MAX_UA = 200
MAX_ADDRESS = 64


def _printable(text, limit):
    """`text` with control characters (and line or paragraph separators)
    removed, cut to `limit` characters: what a client sends is logged, so it
    must not be able to start a line of its own."""
    clean = ''.join(c for c in text if unicodedata.category(c) not in ('Cc', 'Cf', 'Zl', 'Zp'))
    return clean[:limit]


def client_address(request):
    """The address the request came from, for the log.

    The site's nginx (``include proxy_params``, the Debian file) sets
    ``X-Real-IP`` to the connecting peer ($remote_addr), overwriting any such
    header the client sent, and ``X-Forwarded-For`` to the client's own header
    *plus* the peer ($proxy_add_x_forwarded_for): so the first entry of
    X-Forwarded-For is whatever the client chose to write, and cannot be
    trusted. The gunicorn socket is a unix socket, so only nginx can set
    these. X-Real-IP is used; REMOTE_ADDR (which is no address at all behind a
    unix socket) is the fallback for a request that did not come through
    nginx, such as the test client."""
    address = request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR') or ''
    return _printable(address.strip(), MAX_ADDRESS) or '-'


def client_agent(request):
    return _printable(request.META.get('HTTP_USER_AGENT', ''), MAX_UA) or '-'


def confirmed_at():
    """Now, as ISO 8601 with the offset: the `at` of a power or link answer, taken once the switch has been written
    and read back. A dashboard reading (SwitchView.read_at, stamped when the read starts) that started after it shows
    the change, so the page keeps what the switch confirmed until such a reading arrives (fpgas.online-site's
    power-button.js; the hold wart of round 5b)."""
    return datetime.now().astimezone().isoformat()


def log_power(ref, on, request, result):
    """The one INFO line for a power request: there is no login, so who is
    the client address and what it said it was."""
    log.info("poe %s switch=%s port=%s from=%s ua=%s result=%s",
             'on' if on else 'off', ref.switch if ref.switch is not None else '-', ref.port,
             client_address(request), client_agent(request), result)


@poe_view(with_request=True)
def power(ref, request, body):
    # switch the port on or off (not a cycle), sharing toggle's per-port
    # claim: the dashboard's PoE switch. The answer says how long the port is
    # now held (`next_in`, seconds), so the page can count it down.
    on = body.get('on')
    if not isinstance(on, bool):
        raise PoeRequestError("'on' must be true or false")

    hold = hold_after(on)
    poe = open_port(ref)  # the configuration is complete before anything is claimed (PoeConfigError)
    wait = seconds_until_toggle_allowed(ref, leaves_on=on)
    if wait:
        log_power(ref, on, request, f'rate-limited {wait}s')
        return too_soon(str(CycleHeld(ref, wait)), wait, HELD)

    try:
        with owed.lock(ref) as held:
            if not held:
                # the switch poller (an on that a power cycle did not finish) or a power cycle is switching this port
                release_toggle_claim(ref)
                log_power(ref, on, request, f'rate-limited {owed.BUSY_RETRY_SECONDS}s (port locked)')
                return too_soon(str(CycleHeld(ref, owed.BUSY_RETRY_SECONDS, LOCKED)), owed.BUSY_RETRY_SECONDS, LOCKED)
            # A person decides the port's power, so an on that a power cycle still owes it is not done any more. For
            # an off that goes before the write: an off the switch carried out without answering is not undone. For
            # an on, only once the switch confirmed it: a failed on keeps the owed on, which the switch poller does.
            owed.forget_finished(ref)  # a person decides the port's power now: an earlier cycle's on is old news
            if not on:
                owed.clear(ref)
            state = poe.set(on)
            if on and state == "on":
                owed.clear(ref)
    except Exception as e:
        # nothing is known to have happened: someone may try again at once
        release_toggle_claim(ref)
        log_power(ref, on, request, f'error {type(e).__name__}')
        if isinstance(e, (NetgearSwitchError, PoeSwitchError, PoeConfigError, PoeRequestError)):
            raise  # poe_view answers these (502, 503, 400)
        log.exception("%s: switching %s failed", ref, "on" if on else "off")
        return JsonResponse({'error': f'switch: the write failed ({type(e).__name__}); try again'}, status=502)
    log_power(ref, on, request, state)
    if not on and state == "off":
        release_lease(ref, "power-off")
    if state != ("on" if on else "off"):
        # the switch did not take it: the port is as it was, so it is not held, and can be tried again at once
        release_toggle_claim(ref)
        hold = 0
    notify_dcws(ref, "set", state)  # last: the switch's work, the lease and the claim are done
    return JsonResponse({'state': state, 'next_in': hold, 'at': confirmed_at()})


def log_link(ref, enabled, request, result):
    """The one INFO line for a link request, as log_power's."""
    log.info("link %s switch=%s port=%s from=%s ua=%s result=%s",
             'enable' if enabled else 'disable', ref.switch if ref.switch is not None else '-', ref.port,
             client_address(request), client_agent(request), result)


@poe_view(with_request=True)
def link(ref, request, body):
    # enable or disable the port at the switch (IF-MIB ifAdminStatus): the dashboard's link badge (Tim, 17 Oct 2026:
    # "Clicking the badge should turn the link on / off"). The same guards as power (an access port only, the site's
    # policy, same-origin JSON) and the same holds, kept apart from the power's.
    enabled = body.get('enabled')
    if not isinstance(enabled, bool):
        raise PoeRequestError("'enabled' must be true or false")

    hold = hold_after(enabled)
    poe = open_port(ref)  # the configuration is complete before anything is claimed (PoeConfigError)
    wait = seconds_until_toggle_allowed(ref, leaves_on=enabled, kind="link")
    if wait:
        log_link(ref, enabled, request, f'rate-limited {wait}s')
        return too_soon(f'the link of {ref} was switched a moment ago; try again in {wait} seconds. '
                        f'Nothing was sent to the switch', wait, HELD)

    try:
        state = poe.set_link(enabled)
    except Exception as e:
        # the switch did not take it (the library reads it back), or did not answer: someone may try again at once
        release_toggle_claim(ref, kind="link")
        log_link(ref, enabled, request, f'error {type(e).__name__}')
        if isinstance(e, (NetgearSwitchError, PoeSwitchError, PoeConfigError, PoeRequestError)):
            raise  # poe_view answers these (502, 503, 400)
        log.exception("%s: %s the link failed", ref, "enabling" if enabled else "disabling")
        return JsonResponse({'error': f'switch: the write failed ({type(e).__name__}); try again'}, status=502)
    if state is None:
        # the switch no longer lists the port: nothing is known of its state, so say so rather than answer null
        release_toggle_claim(ref, kind="link")
        log_link(ref, enabled, request, 'error port-not-listed')
        return JsonResponse({'error': f'switch: {ref} is not listed by the switch after the write; '
                                      f'its link state is not known'}, status=502)
    log_link(ref, enabled, request, state)
    if state != ("enabled" if enabled else "disabled"):
        release_toggle_claim(ref, kind="link")
        hold = 0
    notify_dcws(ref, "set", state, what="link")  # last: the switch's work and the claim are done
    return JsonResponse({'link': state, 'next_in': hold, 'at': confirmed_at()})
