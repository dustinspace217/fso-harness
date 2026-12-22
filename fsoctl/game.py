"""Game verbs that talk to the bridge: state, sexps, popups, opt-in Lua and raw events.

Every call first requires a running engine (launcher.require_running), so a dead session answers
at once with EXIT_ENGINE and a crash_report hint instead of waiting out a timeout (Review Focus 2).
The eval gate is checked here as well as in the bridge, so a refusal never depends on the bridge
alone, and every allowed eval is written to the session's audit.log before it is sent.
"""
import argparse
import os
import re
import time
from pathlib import Path
from dataclasses import asdict, dataclass
from typing import Any

from . import channel, docs, launcher, logs, lua_check, session
from .cli import register
from .errors import EXIT_BRIDGE, EXIT_ENGINE, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from .platform import safefs

_MODES = ("eval", "run", "number")
LIST_LIMIT_MAX = 1000
# Sexp operators that run Lua: script-eval, script-eval-block/-bool/-num/-string, multi-eval
# (this build's sexps.html). Without a check, `sexp` would be a way around --allow-eval (found by a
# background security review of the Task 11 commit). WHY "contains eval" and not a parser of our
# own: a second review found our regex and FSO's tokenizer could disagree (e.g. a zero-width space
# before the operator). FSO only treats a token as an operator on an exact name match, and no
# deprecated-name alias maps to these (sexp.cpp get_sexp), so every Lua-running sexp contains the
# letters "eval". Any other expression that happens to contain them also needs --allow-eval.
_SCRIPT_SEXP = re.compile("eval", re.IGNORECASE)
# The engine copies a sexp into `char buf[8192]` before parsing (sexp.cpp run_sexp, strcpy_s) and
# aborts on overflow. Counted in UTF-8 bytes, as the copy is. QA fix wave 1 has the bridge refuse
# 8000 bytes or more of assembled sexp text; this side uses the same boundary.
_SEXP_MAX_BYTES = 8000
# wait_for names are pasted into a sexp as a quoted string, and the engine reads a quoted string
# only up to 31 bytes (TOKEN_LENGTH 32; get_sexp cuts it with a warning), so a longer name would
# be compared cut short. The bridge refuses the same (quoted(), issue #32 QA FR-1, FR2-1).
_NAME_MAX_BYTES = 32
_ECHO_MAX = 200     # caller text quoted back in a message is clipped to this many characters


def _clip(text: str) -> str:
    """Return caller text shortened to _ECHO_MAX characters plus "…", for error messages."""
    return text if len(text) <= _ECHO_MAX else text[:_ECHO_MAX] + "…"


def check_sexp_length(what: str, text: str, limit: int = _SEXP_MAX_BYTES) -> None:
    """Raise EXIT_USAGE if `text` is `limit` UTF-8 bytes or more; `what` names it in the message."""
    size = len(text.encode("utf-8", errors="surrogatepass"))
    if size >= limit:
        raise HarnessError(EXIT_USAGE, f"{what} is {size} bytes; it must be under {limit}",
                           "the engine's sexp buffer is 8192 bytes; shorten or split it")


def check_mode(mode: str) -> str:
    """Return a valid sexp mode ("eval" | "run" | "number") or raise EXIT_USAGE."""
    if mode not in _MODES:
        raise HarnessError(EXIT_USAGE, f"bad mode {_clip(mode)!r}",
                           f"use one of {', '.join(_MODES)}")
    return mode


def _require_game(sid: str) -> session.Session:
    """Return the running session; refuse at once (EXIT_REFUSED) if it is not a game session.

    WHY (QA CR-15): a qtFRED session has no bridge, so a game verb sent to one used to wait out
    its whole timeout and report EXIT_TIMEOUT, which reads as "the game is stuck".
    """
    sess = launcher.require_running(sid)
    if sess.kind != "game":
        raise HarnessError(EXIT_REFUSED, f"session {sid} is a {sess.kind} session; game verbs "
                           "need a game session", "use the fred_* verbs for qtFRED sessions")
    return sess


def call(sid: str, cmd: str, args: dict | None = None, timeout: float = 10.0) -> Any:
    """Send one bridge command to a running game session, with engine-death detection."""
    sess = _require_game(sid)
    return channel.Channel(sess).send(cmd, args, timeout=timeout,
                                      alive=lambda: launcher.alive(sess))


def _state(sid: str, lists: dict) -> dict:
    """Send the state command. `lists` = {"ships", "goals", "events": bool; "limit", "offset":
    int}: which lists to include and which slice of each. Raises EXIT_USAGE for a limit below 1
    or a negative offset. WHY a dict: the five-argument limit this package's functions keep
    (ruff.toml)."""
    if lists["limit"] < 1 or lists["offset"] < 0:
        raise HarnessError(EXIT_USAGE, "state: limit must be 1 or more and offset 0 or more "
                                       f"(got limit {lists['limit']}, offset {lists['offset']})",
                           "e.g. --limit 200 --offset 200")
    return call(sid, "state", {**lists, "limit": min(lists["limit"], LIST_LIMIT_MAX)},
                timeout=20)


def state(sid: str, ships: bool = True, goals: bool = True, events: bool = True,
          limit: int = 200) -> dict:
    """Return game state, mission time, player, ships, goals and event statuses.

    Each list holds its first `limit` entries (at most LIST_LIMIT_MAX). ships_total /
    goals_total / events_total and the matching *_truncated flags say whether more follow;
    the entries after them are read with the `state` command's --offset.
    """
    return _state(sid, {"ships": ships, "goals": goals, "events": events, "limit": limit,
                        "offset": 0})


def sexp(sid: str, expr: str, mode: str = "eval") -> dict:
    """Evaluate a sexp as a boolean ("eval"), a number ("number"), or run it in a when ("run").

    Sexps that run Lua (script-eval*, multi-eval) need --allow-eval and are audited, like `lua`.
    """
    check_mode(mode)
    check_sexp_length("sexp", expr)
    if _SCRIPT_SEXP.search(expr):
        _gate(sid, "sexp-script", expr)
    return call(sid, "sexp", {"expr": expr, "mode": mode})


def _gate(sid: str, kind: str, text: str) -> None:
    """Refuse unless the session allows eval; audit the action when it does."""
    sess = _require_game(sid)
    if not sess.allow_eval:
        raise HarnessError(EXIT_REFUSED, f"{kind} is off for this session",
                           "relaunch with --allow-eval")
    session.audit(sess, kind, text)


def lua(sid: str, code: str, require_checked: bool = False) -> dict:
    """Run free-form Lua in the engine (opt-in, audited); returns {"value": tostring(result)}.

    Before sending, the code (and files it loadfile()s) is checked against this build's cached
    API reference for the mistakes that abort the engine past pcall (fsoctl/lua_check.py); the
    reply's "lua_check" says whether the check ran. With require_checked, code the check did not
    fully read (no reference, a load it could not follow) is refused, not sent (issue #86).
    """
    _gate(sid, "lua", code)
    sess = _require_game(sid)
    # The check is an extra: if anything in it fails (no FS2PATH, a binary being rebuilt, a
    # damaged cache), send the code as before and say why the check did not run (QA CR-3).
    ref = None
    try:
        # The reference of the engine this session runs: looked up by the hash its launch
        # recorded, in its own game folder. A file rebuilt or replaced under the running engine
        # has another API, and a check against it could pass a name the running engine lacks
        # (issue #51 and its QA CR-1). An older record has no hash: then any file not known to
        # have changed is used. A hash of a file the engine did not start (replaced during the
        # launch, QA FR-2) is not used.
        launched = sess.switches.get("engine_hash")
        if launcher.runs_launched_file(sess) is False:
            launched, changed = None, True
        else:
            changed = launcher.engine_file_changed(sess)
        ref = None if changed and not launched else docs.cached_reference(
            sess.engine, sess.mods, Path(sess.fs2path), launched)
        found, unchecked = lua_check.check(code, ref / "scripting.json") if ref else ([], [])
        status = "passed" if ref else "skipped: no api_docs cache for this build"
        if not ref and sess.network == "sandbox":
            # Never point at api_docs here: it runs the build it is given outside the sandbox.
            status = ("skipped: no API reference for this build (api_docs would run it outside the "
                      "sandbox)")
        elif changed and not ref:
            # api_docs would build the NEW file's reference, which is not this session's (CR-5)
            status = ("skipped: the engine file changed since this session started and no "
                      "reference of the engine as launched is cached; launch again to check "
                      "against the new build")
        elif changed:
            # Where the running image cannot be compared (Windows, a wrapper), a rebuild in the
            # moment between the launch's scan and the engine's start cannot be ruled out: say so
            # (issue #51 QA XFA-2).
            status = ("passed (against the engine as launched; its file has changed since" +
                      ("" if launcher.runs_launched_file(sess) else
                       ", and the running image could not be compared with it") + ")")
    except Exception as e:   # deliberate fail-open (see above); the reply carries the reason
        found, unchecked, status = [], [], f"skipped: check error: {e}"
    if found:
        raise HarnessError(EXIT_REFUSED, "Lua refused before sending (it would abort the engine): "
                           + "; ".join(found), f"names checked against {ref}/scripting.json "
                           "(readable form: scripting.lua next to it)")
    if require_checked and (unchecked or not status.startswith("passed")):
        # the hint names no tool when the check did not run: status already says why, and for
        # a sandbox session api_docs would run the build outside the sandbox (C86-4)
        if unchecked:
            what = f"not read: {', '.join(unchecked)}"
            hint = "send only code the check can read (see the list), or drop --require-checked"
        elif status.startswith("skipped: no api_docs cache"):
            # not a sandbox session (that status names the sandbox), so api_docs is safe here
            what, hint = status, "run api_docs for this build first, or drop --require-checked"
        else:
            what, hint = status, "the reason is in the message; or drop --require-checked"
        raise HarnessError(EXIT_REFUSED, f"Lua refused before sending: --require-checked, and "
                           f"the check could not read all of it ({what})", hint)
    reply = call(sid, "lua", {"code": code})
    reply["lua_check"] = status + (f" (not checked: {', '.join(unchecked)})" if unchecked else "")
    return reply


def post_event(sid: str, name: str) -> dict:
    """Post a raw game event by name, e.g. GS_EVENT_QUIT_GAME (opt-in, audited)."""
    _gate(sid, "post_event", name)
    return call(sid, "post_event", {"name": name})


def answer_popup(sid: str, choice: int = 0) -> dict:
    """Answer the popup that is open now with button index `choice` (0 = first button)."""
    return call(sid, "answer_popup", {"choice": choice})


_AXES = ("pitch", "heading", "bank", "forward")
_PILOT_SECONDS = (0.05, 60.0)
_COMPRESSION = (10, 6400)   # percent; FSO's own range tops out at 64x


def check_pilot_args(pitch: float = 0, heading: float = 0, bank: float = 0, forward: float = 0,
                     seconds: float = 1.0, **_fire) -> None:
    """Raise EXIT_USAGE unless every axis is in [-1, 1] and seconds in [0.05, 60]."""
    for name, value in zip(_AXES, (pitch, heading, bank, forward), strict=True):
        if not -1.0 <= value <= 1.0:
            raise HarnessError(EXIT_USAGE, f"{name} {value} is outside -1..1", "axes are -1..1")
    if not _PILOT_SECONDS[0] <= seconds <= _PILOT_SECONDS[1]:
        raise HarnessError(EXIT_USAGE, f"seconds {seconds} is outside 0.05..60",
                           "split longer flights into several pilot calls")


@dataclass
class Flight:
    """One pilot command: axes in -1..1 (forward is throttle), fire flags, mission seconds."""
    pitch: float = 0.0
    heading: float = 0.0
    bank: float = 0.0
    forward: float = 0.0
    primary: bool = False
    secondary: bool = False
    cm: bool = False
    seconds: float = 1.0
    # A NEW contact with a ship, debris or an asteroid ends the flight at once
    # (stopped_because "collision", with the direction to what was hit), the way a pilot reacts
    # (Dustin 2026-10-12). Contact that began before the flight does not stop it, so an escape
    # flight can fly off (QA SLA-1). The engine does not report very light debris or asteroid
    # brushes (below its damage threshold), so neither does this (QA CR-4).
    stop_on_collision: bool = True


def pilot(sid: str, **controls: Any) -> dict:
    """Fly the player ship for `seconds` of mission time, then hand control back.

    Receives Flight's fields as keywords (pitch=1.0, primary=True, seconds=2, ...). primary and
    secondary fire every frame (the weapon's own refire rate applies); cm launches countermeasures.
    Returns {"applied_frames", "shots", "mission_time", "completed", "stopped_because",
    "collisions", "collision", "touching"}: collisions = contacts started during the flight,
    collision (or null) the latest one with its direction in the ship's own axes, touching
    whether the ship is still in contact when the flight ends.
    """
    flight = check_flight(controls)
    try:
        return call(sid, "pilot", asdict(flight), timeout=_pilot_timeout(flight.seconds))
    except HarnessError as e:
        # Ruling R5 / Y-4: cancel only a flight the bridge took. A withdrawn pilot never flew,
        # and a cancel sent anyway could stop the NEXT caller's flight.
        if e.code != EXIT_TIMEOUT or e.details.get("fate") != "taken_unknown":
            raise
        raise _cancel_after_timeout(sid, e) from e


def check_flight(controls: dict) -> Flight:
    """Return the Flight for pilot's keyword arguments, or raise EXIT_USAGE: a field Flight
    lacks, an axis or seconds out of range, a stop_on_collision that is not a bool. No session
    needed, so a scenario checks its pilot steps with it before the engine starts (issue #85)."""
    try:
        flight = Flight(**controls)
    except TypeError as e:
        fields = ", ".join(Flight.__dataclass_fields__)
        raise HarnessError(EXIT_USAGE, f"bad pilot argument: {e}", f"use {fields}") from e
    check_pilot_args(pitch=flight.pitch, heading=flight.heading, bank=flight.bank,
                     forward=flight.forward, seconds=flight.seconds)
    # The bridge only skips the stop for a literal false, so "false" or 0 would still stop on
    # contact (QA CR-10); it fires for anything but false/nil, so "false" fired the guns (#85,
    # G85-4): refuse anything but a bool.
    for name in ("stop_on_collision", "primary", "secondary", "cm"):
        if not isinstance(getattr(flight, name), bool):
            raise HarnessError(EXIT_USAGE, f"{name} must be true or false",
                               f"got {getattr(flight, name)!r}")
    return flight


def _pilot_timeout(seconds: float) -> float:
    """Return the wall-clock budget (seconds) for a pilot of `seconds` mission seconds."""
    # Mission seconds can take up to 10x longer in wall time at the lowest time compression.
    return seconds * 10 + 10


def _cancel_after_timeout(sid: str, err: HarnessError) -> HarnessError:
    """Cancel the timed-out flight by its seq; return the timeout error to raise, extended.

    WHY (QA SL-5): the bridge may still be flying the ship (a paused mission stops mission time,
    so the flight never ends), holding Lua flight control and refusing every later pilot. The
    cancel names the flight's seq (ruling R5): the bridge stops it only if that flight is still
    the one flying, otherwise it answers {"cancelled": False, "reason": "no matching flight"}.
    Best-effort: if the cancel fails too, the message says the flight may still be running.
    Once the cancel got through, the flight's own late reply is reaped (QA SL2-8, Y-12).
    details["pilot_cancel"] is the cancel's result, or None if it failed.
    """
    seq = err.details["seq"]
    try:
        res = call(sid, "pilot_cancel", {"seq": seq}, timeout=5)
    except HarnessError as c:
        return HarnessError(EXIT_TIMEOUT, f"{err.message}; pilot_cancel failed too ({c.message}), "
                            "so the flight may still be running",
                            "pilot_cancel did not get through: check `fsoctl state`, and stop the "
                            "session if the ship is still under harness control",
                            details={**err.details, "pilot_cancel": None})
    done = ("the flight was cancelled and control handed back" if res.get("cancelled")
            else f"pilot_cancel: {res.get('reason', 'no flight running')}")
    # The flight's own late reply: after a cancel that found no flight, the flight had ended on
    # its own just before, and that reply says why or how it failed (issue #31 QA FR-5, FR2-4,
    # as observe._cancel_advance). A tampered channel is kept in details (QA FR2-5).
    details = {**err.details, "pilot_cancel": res}
    try:
        sess = session.load(sid)     # not a channel fault, and the cancel's answer stands (FR4-5)
    except HarnessError as c:
        return HarnessError(EXIT_TIMEOUT, f"{err.message}; {done}; the session record could not "
                            f"be read: {c.message}", err.hint, details=details)
    late, bad = channel.Channel(sess).late_reply(seq, 2.0)
    if bad:
        details["late_reply"] = bad
        done += f"; its reply could not be read: {bad['error']}"         # QA FR4-4
    if isinstance(late, dict) and late.get("ok") and isinstance(late.get("result"), dict):
        details["late_result"] = late["result"]                          # QA FR4-4
    if isinstance(late, dict) and not res.get("cancelled"):
        result = late.get("result")
        if not late.get("ok"):
            done += f"; the flight had ended before the cancel: {late.get('error', 'unreadable')}"
        elif isinstance(result, dict) and result.get("stopped_because"):
            done += f"; the flight had ended before the cancel ({result['stopped_because']})"
    return HarnessError(EXIT_TIMEOUT, f"{err.message}; {done}", err.hint, details=details)


def autopilot(sid: str, on: bool) -> dict:
    """Hand the player ship to the AI (on) or take it back (off): player-use-ai / -not-use-ai."""
    return call(sid, "autopilot", {"on": on})


def check_time_args(compression: float | None = None, pause: bool = False,
                    resume: bool = False) -> None:
    """Raise EXIT_USAGE unless exactly one sensible time change is requested."""
    if compression is None and not pause and not resume:
        raise HarnessError(EXIT_USAGE, "nothing to do", "give compression, pause or resume")
    if pause and resume:
        raise HarnessError(EXIT_USAGE, "pause and resume together", "pick one")
    if compression is not None and not _COMPRESSION[0] <= compression <= _COMPRESSION[1]:
        raise HarnessError(EXIT_USAGE, f"compression {compression}% is outside 10..6400",
                           "100 = normal speed, 400 = 4x")


def set_time(sid: str, compression: float | None = None, pause: bool = False,
             resume: bool = False) -> dict:
    """Set time compression (percent of 1x), or pause / resume the mission."""
    check_time_args(compression, pause, resume)
    return call(sid, "time", {"compression": compression, "pause": pause, "resume": resume})


_TELEMETRY_ACTIONS = ("on", "off", "read", "clear")


def telemetry(sid: str, action: str, seconds: float | None = None, hz: float | None = None,
              around: str | None = None) -> dict:
    """Switch per-frame flight telemetry on or off, read it, or clear it.

    WHY switchable: recording costs work every frame, and most runs do not need it (Dustin
    2026-10-12). While on, the bridge keeps the last 15000 frames (nose vector, turn rates as a
    fraction of max, speed, aim error to the current target, hull). `read` returns a summary
    (aim error, % of frames within 3 degrees, wiggle = turn-rate sign flips per second) plus
    samples at `hz` (2) over the last `seconds` (10): at most 120 s x 10 Hz, so a read stays
    small. `on` starts a fresh recording (earlier rows are dropped).

    `around` (read only; issue #97): every recorded frame within `seconds` (0.5, at most 5) of one
    event of this mission run, for what is over between two samples (a ram). It is a record's
    number `i` from `events`, or a kind for the newest record of it; only kinds written at the
    moment itself (collision, death, ...: the bridge's refusal lists them).
    """
    if action not in _TELEMETRY_ACTIONS:
        raise HarnessError(EXIT_USAGE, f"bad telemetry action {_clip(action)!r}",
                           f"use one of {', '.join(_TELEMETRY_ACTIONS)}")
    if around is not None:
        return _telemetry_around(sid, action, seconds, hz, around)
    seconds, hz = 10.0 if seconds is None else seconds, 2.0 if hz is None else hz
    if not (0.1 <= seconds <= 120 and 0.1 <= hz <= 10):
        raise HarnessError(EXIT_USAGE, f"telemetry seconds {seconds} / hz {hz} out of range",
                           "seconds 0.1-120, hz 0.1-10")
    return call(sid, "telemetry", {"action": action, "seconds": seconds, "hz": hz})


def _telemetry_around(sid: str, action: str, seconds: float | None, hz: float | None,
                      around: str) -> dict:
    """telemetry()'s `around` form: check the arguments, return the bridge's reply."""
    if action != "read" or hz is not None:
        raise HarnessError(EXIT_USAGE, "telemetry around goes with read, and takes no hz",
                           "it returns every recorded frame near the event")
    seconds = 0.5 if seconds is None else seconds
    if not 0.01 <= seconds <= 5:
        raise HarnessError(EXIT_USAGE, f"telemetry seconds {seconds} out of range",
                           "0.01-5 with around: the time before and after the event")
    r = call(sid, "telemetry", {"action": action, "seconds": seconds, "around": around})
    if "event" not in r:        # a bridge from before this option ignores it
        raise HarnessError(EXIT_REFUSED, "this session's bridge does not know `around`",
                           "launch a new session")
    return r


_WAIT_KINDS = ("state", "mission_time", "event_true", "event_false", "destroyed", "departed",
               "goal", "log", "collision", "damage")
_DAMAGE_KEYS = ("target", "attacker", "lethal")
_WAIT_WHAT = {"collision": "a new contact", "damage": "a matching hit"}  # timeout wording
_DEADLINE_SLACK_SEC = 30.0     # bridge-side deadline beyond the caller's own timeout
_WAIT_MAX_SEC = 3600.0


def check_wait_kind(kind: str) -> str:
    """Return a valid wait kind or raise EXIT_USAGE."""
    if kind not in _WAIT_KINDS:
        raise HarnessError(EXIT_USAGE, f"bad wait kind {_clip(kind)!r}",
                           f"use one of {', '.join(_WAIT_KINDS)}")
    return kind


# Characters FSO's sexp reader treats as structure, refused in names the bridge pastes into sexp
# text (QA SA-1): `"` delimits strings, `!` is turned into `"` before parsing (sexp.cpp, the
# "HACK: ! -> \"" loop), and ( ) open and close operators. The SA-1 probe ran Lua through an event
# name with no --allow-eval. Control characters (C0, DEL, C1) are refused too: the harness does
# not support names containing them. QA fix wave 1 has the bridge refuse these as well; this side
# keeps the refusal from depending on the bridge alone, as the eval gate does.
_SEXP_UNSAFE = re.compile(r'["!()\x00-\x1f\x7f-\x9f]')
# What the BRIDGE refuses to put into a sexp (fsoharness.lua quoted(): empty, ! " ( ) or Lua's %c,
# which in the C locale is 0x00-0x1f and 0x7f, or NAME_MAX_BYTES bytes and more). _SEXP_UNSAFE
# above is stricter on purpose: it also refuses C1 controls in names fsoctl SENDS. This one says
# which event names the bridge can READ the status of, for `checks` (tests/test_checks_unit.py
# compares it with the bridge's text).
_BRIDGE_UNQUOTABLE = re.compile(r'["!()\x00-\x1f\x7f]')
_NAME_KINDS = ("event_true", "event_false", "destroyed", "departed")
_LOG_TAIL = 4096                  # bytes searched for the last newline when a log wait starts
_LOG_READ_MAX = 4 * 1024 * 1024   # bytes read per poll at most; the rest waits for the next poll


def bridge_reads_name(name: str) -> bool:
    """True when the bridge can ask the engine for the status of an event with this name (its
    quoted() takes it). Receives the name as a check file gives it; bytes are counted as UTF-8,
    as the engine holds a UTF-8 mission's names."""
    return (name != "" and _BRIDGE_UNQUOTABLE.search(name) is None
            and len(name.encode("utf-8", errors="surrogatepass")) < _NAME_MAX_BYTES)


def check_wait_name(sid: str, kind: str, value: Any) -> None:
    """Refuse (EXIT_REFUSED) an event/ship name that could change the sexp the bridge builds.

    Receives the wait kind and its value; returns nothing. Over-long names are EXIT_USAGE. A name
    holding the letters "eval" needs no --allow-eval: the bridge puts it, quoted, into a fixed
    operator, so it cannot run Lua (issue #32 item 6 and QA CR-5; the bridge refuses the same
    characters and lengths). A name of 32 bytes or more is refused (EXIT_REFUSED, as the bridge
    does): the engine would read it cut short.
    """
    if kind not in _NAME_KINDS:
        return
    text = str(value)
    size = len(text.encode("utf-8", errors="surrogatepass"))
    if size >= _NAME_MAX_BYTES:
        raise HarnessError(EXIT_REFUSED, f"{kind} name {_clip(text)!r} is {size} bytes; the engine "
                           f"reads a name in a sexp only up to {_NAME_MAX_BYTES - 1}",
                           "such an event is listed in the event log's events_unwatched record; "
                           "wait for what it causes instead")
    bad = _SEXP_UNSAFE.search(text)
    if bad:
        raise HarnessError(EXIT_REFUSED, f"{kind} name {_clip(text)!r} contains "
                           f"{bad.group()!r}, which a sexp would read as structure",
                           'names cannot contain " ! ( ) or control characters; list the real '
                           "names with `fsoctl state`")


def _log_start(sess: session.Session) -> dict:
    """Return the log-wait cursor: which log to read and the byte offset where new lines begin.

    The offset is just after the last complete line, so a line the engine is halfway through
    writing when the wait starts counts as new once it is finished (block-buffered stdout stops
    mid-line; QA CR-3, SF-6). No newline in the last _LOG_TAIL bytes of a longer file: start at
    the end.
    """
    source = "fso" if logs.exists(sess, "fso") else "engine"
    cur = {"sess": sess, "source": source, "offset": 0}
    try:
        with safefs.open_read(logs.base(sess, source), logs.rel(sess, source)) as f:
            size = os.fstat(f.fileno()).st_size
            back = min(size, _LOG_TAIL)
            f.seek(size - back)
            nl = f.read(back).rfind(b"\n")
    except OSError:              # missing, or no longer a plain file (safefs): start at 0
        return cur
    if nl < 0:   # no newline in the tail: a short file is one unfinished line, a long one is old
        nl = -1 if back == size else back - 1
    cur["offset"] = size - back + nl + 1
    return cur


def _new_log_lines(cur: dict) -> list[str]:
    """Return complete lines written since the last call, advancing the cursor past them only.

    Reads only the new bytes (QA CR-3: a debug log can run to tens of MB, and the old code re-read
    all of it every poll) and leaves an unfinished last line for the next poll. If the debug log
    appears after the wait started, the wait switches to it from its first byte: all of it is new.
    """
    if cur["source"] != "fso" and logs.exists(cur["sess"], "fso"):
        cur.update(source="fso", offset=0)
    try:
        with safefs.open_read(logs.base(cur["sess"], cur["source"]),
                              logs.rel(cur["sess"], cur["source"])) as f:
            size = os.fstat(f.fileno()).st_size
            if size < cur["offset"]:          # truncated or replaced: read it from the start
                cur["offset"] = 0
            f.seek(cur["offset"])
            data = f.read(min(size - cur["offset"], _LOG_READ_MAX))
    except OSError:              # missing, or no longer a plain file (safefs)
        return []
    end = data.rfind(b"\n")
    if end < 0:
        if len(data) < _LOG_READ_MAX:
            return []
        end = len(data) - 1   # one line longer than the cap: take it whole so the wait moves on
    cur["offset"] += end + 1
    return data[:end + 1].decode(errors="replace").splitlines()


def _compile(pattern: str) -> re.Pattern:
    """Compile a user regex or raise EXIT_USAGE."""
    try:
        return re.compile(pattern)
    except re.error as e:
        raise HarnessError(EXIT_USAGE, f"bad regex: {e}", "use Python regex syntax") from e


def _poll_once(sid: str, kind: str, value: Any, log: dict | None) -> tuple[bool, Any]:
    """Evaluate the condition once; for "log", only lines written after the wait began count."""
    if log is None:
        r = call(sid, "check", {"kind": kind, "value": value}, timeout=10)
        return r["met"], r.get("detail")
    hit = next((line for line in _new_log_lines(log["cursor"]) if log["pattern"].search(line)),
               None)
    return hit is not None, hit


def damage_condition(value: Any) -> dict:
    """Turn a `damage` wait value into the bridge's condition.

    Receives the value: "any" (or empty) for any hit, or comma-separated filters target=SHIP,
    attacker=SHIP, lethal=1|0. Returns the filters as a dict; the bridge counts
    from the hit it has seen last when it takes the command (H.claim_cond), so no session counter
    is sent (a replayed command would carry the recording's). The bridge compares the names itself
    (no sexp is built from them). Raises EXIT_USAGE on an unknown or malformed filter. A session
    whose On Ship Damage hook is not installed is refused by the bridge when it takes the command
    (the wait could never be met).
    """
    cond: dict[str, Any] = {}
    text = "" if value is None else str(value).strip()
    for part in ([] if text.lower() in ("", "any") else text.split(",")):
        key, sep, val = part.partition("=")
        key, val = key.strip().lower(), val.strip()
        if not sep or key not in _DAMAGE_KEYS or not val:
            raise HarnessError(EXIT_USAGE, f"damage filter {_clip(part)!r} is not KEY=VALUE",
                               "use any, or comma-separated target=SHIP, attacker=SHIP, lethal=1|0")
        if key == "lethal":
            if val not in ("0", "1"):
                raise HarnessError(EXIT_USAGE, "lethal must be 1 or 0",
                                   "e.g. target=Alpha 1,lethal=1")
            cond[key] = val == "1"
        else:
            cond[key] = val
    return cond

def _collision_baseline(sid: str) -> int:
    """Return the engine-run contact count now, the baseline a collision wait compares against.

    Receives the session id. Raises EXIT_BRIDGE when the reply has no count, which is what a
    bridge older than collision alerts answers (QA SF-9: a raw index gave a TypeError traceback).
    """
    base = call(sid, "check", {"kind": "collision", "value": -1}, timeout=10)
    detail = base.get("detail")
    total = detail.get("total") if isinstance(detail, dict) else None
    if not isinstance(total, int) or isinstance(total, bool):
        raise HarnessError(EXIT_BRIDGE,
                           f"the bridge reported no collision count: {_clip(str(base))}",
                           "the loaded bridge may predate collision alerts; stop and launch again")
    return total


def _bridge_wait(sid: str, sess: session.Session, kind: str, value: Any,
                 timeout: float) -> dict | None:
    """Wait inside the bridge: one command, answered on the first frame the condition holds.

    Returns wait_for's result plus the bridge's `frame` and `mission_time` of that frame, or None
    when this session's bridge has no `wait` (a session launched by an older fsoctl, or a bridge
    that refuses the name): the caller then polls `check` as before. On timeout the wait is
    cancelled in the bridge (it would otherwise keep testing its condition every frame); after a
    cancel that found no wait (normally because the wait ended just before) its reply is read,
    and met is returned as met.
    WHY: polling cost a file exchange four times a second and
    could miss a condition that held for less than a poll.
    """
    if not sess.switches.get("observe"):
        return None
    start = time.monotonic()
    try:
        # deadline_sec: the bridge drops the wait itself if this process dies before cancelling
        r = call(sid, "wait", {"kind": kind, "value": value,
                               "deadline_sec": timeout + _DEADLINE_SLACK_SEC}, timeout=timeout)
    except HarnessError as e:
        if e.code == EXIT_REFUSED and e.message.startswith("unknown command wait"):
            return None
        if e.code != EXIT_TIMEOUT or "seq" not in e.details:
            raise
        what = f"{kind} {_WAIT_WHAT.get(kind, repr(_clip(str(value))))}"
        return _wait_timed_out(sess, what, timeout, start, e)
    if not isinstance(r, dict) or "met" not in r:
        return None
    return {"met": True, "after_sec": round(time.monotonic() - start, 2),
            "detail": r.get("detail"), "frame": r.get("frame"), "mission_time": r.get("t")}


def _wait_timed_out(sess: session.Session, what: str, timeout: float, start: float,
                    e: HarnessError) -> dict:
    """A bridge wait that timed out: cancel it if the bridge took it, read the reply a cancel that
    found nothing leaves, and return a met result or raise the timeout saying what happened
    (issue #31). Receives the session, the condition in words ("kind value"), the timeout, the
    wait's start time and the timeout error."""
    sid = sess.id
    last: Any = None
    ended = ""
    details = dict(e.details)        # seq and fate, as the other two verbs keep (QA FR5-4)
    if e.details.get("fate") == "taken_unknown":
        try:
            cancel = call(sid, "wait_cancel", {"seq": e.details["seq"]}, timeout=5)
            last = cancel.get("last")
            details["wait_cancel"] = cancel
        except HarnessError:
            cancel, last = None, ("(wait_cancel failed; the bridge may still be testing the "
                                  "condition)")
        # Only a cancel that found no wait leaves a reply: the bridge answers and drops a wait in
        # one tick, so the wait normally ended between the last reply check and the cancel, met
        # or failed (issue #31 QA FR2-2, WP-4). A cancelled wait gets no reply.
        late = None
        if cancel is not None and not cancel.get("cancelled"):
            late, bad = channel.Channel(sess).late_reply(e.details["seq"], 1.0)
            # the cancel's own answer (QA FR4-1); not "the wait ended", which on Windows a third
            # party holding the command file could make untrue (QA FR5-2)
            ended = f"; wait_cancel: {cancel.get('reason', 'nothing to cancel')}"
            if bad:
                details["late_reply"] = bad                                       # QA FR4-2
                ended += f"; its reply could not be read: {bad['error']}"         # QA FR5-1
            elif late is None:
                ended += ", and no reply came within 1 s"
        res = late.get("result") if isinstance(late, dict) and late.get("ok") else None
        if isinstance(res, dict) and res.get("met"):
            return {"met": True, "after_sec": round(time.monotonic() - start, 2),
                    "detail": res.get("detail"), "frame": res.get("frame"),
                    "mission_time": res.get("t"), "note": "met as the wait timed out"}
        if late == {}:
            ended += "; it ended, but its reply was not readable"         # QA FR4-1
        elif isinstance(late, dict) and not late.get("ok"):
            ended += f"; the wait failed: {late.get('error', 'unreadable')}"
    raise HarnessError(EXIT_TIMEOUT, f"{what} not met in {timeout:.0f}s "
                       f"(last: {_clip(str(last))}){ended}",
                       "take a screenshot or check `fsoctl state`", details=details)


def wait_for(sid: str, kind: str, value: Any, timeout: float = 60.0, poll: float = 0.25) -> dict:
    """Block until a condition holds; return {"met": True, "after_sec", "detail"}.

    Kinds: state (name), mission_time (seconds, met when reached), event_true / event_false
    (event name), goal ("Name=complete|failed|incomplete"), destroyed / departed (ship or wing),
    log (Python regex on lines written after the call), collision (any value; met once the player
    starts a new contact after the call; detail.last is the latest contact when the poll saw it,
    detail.touching whether still in contact), damage ("any" or comma-separated target=SHIP,
    attacker=SHIP, lethal=1|0; met by the first hit after the call that matches, from the On Ship
    Damage hook; detail.hit is that hit). Bounded by timeout (max
    3600 s); an engine that exits ends the wait at once with EXIT_ENGINE. Event and ship names
    with sexp delimiters are refused (check_wait_name). Every kind but log needs a game session
    (it asks the bridge). Where the session's bridge has `wait` (_bridge_wait), the condition is
    tested there on every frame and the result also carries that frame and its mission time.
    """
    check_wait_kind(kind)
    sess = launcher.require_running(sid) if kind == "log" else _require_game(sid)
    check_wait_name(sid, kind, value)
    timeout = min(timeout, _WAIT_MAX_SEC)
    log = None
    if kind == "log":
        log = {"pattern": _compile(str(value)), "cursor": _log_start(sess)}
    if kind == "damage":      # met by the next hit after this call that passes the filters
        value = damage_condition(value)
    if log is None:
        # collision: "now" makes the bridge count from the contact it saw last when it takes the
        # command; only the polling fallback below needs the count read first
        done = _bridge_wait(sid, sess, kind, "now" if kind == "collision" else value, timeout)
        if done is not None:
            return done
    if kind == "collision":   # the value is ignored: met by the next new contact after this call
        value = _collision_baseline(sid)
    start = time.monotonic()
    detail = None
    while time.monotonic() - start < timeout:
        if not launcher.alive(sess):
            raise HarnessError(EXIT_ENGINE, "engine exited while waiting",
                               f"run `fsoctl crash_report {sid}`")
        met, detail = _poll_once(sid, kind, value, log)
        if met:
            return {"met": True, "after_sec": round(time.monotonic() - start, 2), "detail": detail}
        time.sleep(poll)
    what = _WAIT_WHAT.get(kind, repr(_clip(str(value))))
    raise HarnessError(EXIT_TIMEOUT, f"{kind} {what} not met in {timeout:.0f}s "
                       f"(last: {_clip(str(detail))})",
                       "take a screenshot or check `fsoctl state`")


# ---- command line ----------------------------------------------------------------------------

def _cfg_state(p: argparse.ArgumentParser) -> None:
    """Add the `state` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--no-ships", action="store_true")
    p.add_argument("--no-goals", action="store_true")
    p.add_argument("--no-events", action="store_true")
    p.add_argument("--limit", type=int, default=200,
                   help="entries per list (at most 1000)")
    p.add_argument("--offset", type=int, default=0,
                   help="skip this many entries of each list (read on when *_truncated is true)")


@register("state", "game state, player, ships, goals and events", _cfg_state)
def _cli_state(args: argparse.Namespace) -> dict:
    """CLI wrapper for the state command."""
    return _state(args.id, {"ships": not args.no_ships, "goals": not args.no_goals,
                            "events": not args.no_events, "limit": args.limit,
                            "offset": args.offset})


def _cfg_sexp(p: argparse.ArgumentParser) -> None:
    """Add the `sexp` verb's arguments."""
    p.add_argument("id")
    p.add_argument("expr", help='e.g. "( is-destroyed-delay 0 !Alpha 2! )"')
    p.add_argument("--mode", choices=_MODES, default="eval")


@register("sexp", "evaluate or run a sexp in the mission", _cfg_sexp)
def _cli_sexp(args: argparse.Namespace) -> dict:
    """CLI wrapper for sexp()."""
    return sexp(args.id, args.expr, args.mode)


def _cfg_lua(p: argparse.ArgumentParser) -> None:
    """Add the `lua` verb's arguments."""
    p.add_argument("id")
    p.add_argument("code", help="Lua 5.1 chunk; its return value is stringified")
    p.add_argument("--require-checked", action="store_true",
                   help="refuse code the pre-check could not fully read (no API reference, "
                   "a load it cannot follow)")


@register("lua", "run free-form Lua (session must allow eval)", _cfg_lua)
def _cli_lua(args: argparse.Namespace) -> dict:
    """CLI wrapper for lua()."""
    return lua(args.id, args.code, args.require_checked)


def _cfg_event(p: argparse.ArgumentParser) -> None:
    """Add the `post_event` verb's arguments."""
    p.add_argument("id")
    p.add_argument("name", help="game event, e.g. GS_EVENT_QUIT_GAME")


@register("post_event", "post a raw game event (session must allow eval)", _cfg_event)
def _cli_post_event(args: argparse.Namespace) -> dict:
    """CLI wrapper for post_event()."""
    return post_event(args.id, args.name)


def _cfg_popup(p: argparse.ArgumentParser) -> None:
    """Add the `answer_popup` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--choice", type=int, default=0, help="button index, 0 = first")


@register("answer_popup", "answer the open popup", _cfg_popup)
def _cli_answer_popup(args: argparse.Namespace) -> dict:
    """CLI wrapper for answer_popup()."""
    return answer_popup(args.id, args.choice)


def _cfg_pilot(p: argparse.ArgumentParser) -> None:
    """Add the `pilot` verb's arguments."""
    p.add_argument("id")
    for axis in _AXES:
        p.add_argument(f"--{axis}", type=float, default=0.0)
    p.add_argument("--primary", action="store_true", help="fire primaries every frame")
    p.add_argument("--secondary", action="store_true")
    p.add_argument("--cm", action="store_true", help="launch countermeasures")
    p.add_argument("--seconds", type=float, default=1.0, help="mission seconds, 0.05-60")
    p.add_argument("--no-stop-on-collision", dest="stop_on_collision", action="store_false",
                   help="keep flying through a contact (default: stop and report it)")


@register("pilot", "fly the player ship for a few seconds", _cfg_pilot)
def _cli_pilot(args: argparse.Namespace) -> dict:
    """CLI wrapper for pilot()."""
    return pilot(args.id, pitch=args.pitch, heading=args.heading, bank=args.bank,
                 forward=args.forward, primary=args.primary, secondary=args.secondary,
                 cm=args.cm, seconds=args.seconds, stop_on_collision=args.stop_on_collision)


def _cfg_autopilot(p: argparse.ArgumentParser) -> None:
    """Add the `autopilot` verb's arguments."""
    p.add_argument("id")
    p.add_argument("state", choices=("on", "off"))


@register("autopilot", "let the AI fly the player ship, or take it back", _cfg_autopilot)
def _cli_autopilot(args: argparse.Namespace) -> dict:
    """CLI wrapper for autopilot()."""
    return autopilot(args.id, args.state == "on")


def _cfg_time(p: argparse.ArgumentParser) -> None:
    """Add the `time` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--compression", type=float, help="percent of normal speed, 10-6400")
    p.add_argument("--pause", action="store_true")
    p.add_argument("--resume", action="store_true")


@register("time", "time compression, pause and resume", _cfg_time)
def _cli_time(args: argparse.Namespace) -> dict:
    """CLI wrapper for set_time()."""
    return set_time(args.id, args.compression, args.pause, args.resume)


def _cfg_telemetry(p: argparse.ArgumentParser) -> None:
    """Add the `telemetry` verb's arguments."""
    p.add_argument("id")
    p.add_argument("action", choices=_TELEMETRY_ACTIONS)
    p.add_argument("--seconds", type=float, help="read window, 0.1-120 (default 10); with "
                   "--around the time on each side of the event, 0.01-5 (default 0.5)")
    p.add_argument("--hz", type=float, help="read sample rate, 0.1-10 (default 2)")
    p.add_argument("--around", metavar="EVENT", help="read every recorded frame near this event: "
                   "a kind (collision, death, player_lethal_hit...: the newest one) or a "
                   "record's number from `events`")


@register("telemetry", "per-frame flight telemetry: on, off, read, clear", _cfg_telemetry)
def _cli_telemetry(args: argparse.Namespace) -> dict:
    """CLI wrapper for telemetry()."""
    return telemetry(args.id, args.action, args.seconds, args.hz, args.around)


def _cfg_wait(p: argparse.ArgumentParser) -> None:
    """Add the `wait_for` verb's arguments."""
    p.add_argument("id")
    p.add_argument("kind", choices=_WAIT_KINDS)
    p.add_argument("value", help="state name, seconds, event/ship name, Goal=status, regex, "
                   "or anything for collision")
    p.add_argument("--timeout", type=float, default=60.0)


@register("wait_for", "block until a game condition holds (bounded)", _cfg_wait)
def _cli_wait_for(args: argparse.Namespace) -> dict:
    """CLI wrapper for wait_for(); mission_time takes a number."""
    value: Any = args.value
    if args.kind == "mission_time":
        try:
            value = float(args.value)
        except ValueError as e:
            raise HarnessError(EXIT_USAGE,
                               f"mission_time needs seconds, got {_clip(args.value)!r}",
                               "e.g. wait_for <id> mission_time 30") from e
    return wait_for(args.id, args.kind, value, args.timeout)
