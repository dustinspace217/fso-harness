"""Observation verbs: what happened in the game while the agent was not looking, and where two
runs part.

events       the bridge's event log from a cursor: deaths (with the killer and weapon),
             arrivals, departures, destroyed subsystems, messages, damage (summed per second),
             goal and event changes, contacts, state changes; each with gameplay frame and
             mission time.
damage       the damage ledger for the current run of the mission: who hurt whom, with what.
sitrep       the player's situation in one small reply: hull, shields, energy, target, hostiles
             in range (nearest first, which ones target the player), homing weapons on the
             player with time to impact, goals, the last few events.
summary      the run's outcome in the shape of FSO PR #7897's -sim_result file.
advance      run the mission for N mission seconds (or until a condition or an interrupt),
             then pause it, so the time spent thinking never moves the game.
trace_status the bridge's state-hash trace (one checkpoint per mission second).
diverge      compare two sessions' traces and name the first second, and the ships, at which
             they differ.

Each bridge verb needs a session launched by an fsoctl that installs these commands
(switches["observe"], launcher.OBSERVE_LEVEL); an older session is refused by name. The hooks
behind deaths, arrivals and damage exist only in builds that have them (features.HOOKS); a
build without On Ship Damage has an empty ledger and `damage` says so (available: false), and
so does a multiplayer client, where the engine never calls the hook (`why` says which).
"""
import argparse
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import channel, game, launcher, paths, session
from .cli import register
from .errors import EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from .platform import safefs

_READ_TIMEOUT = 15.0
_EVENTS_MAX = 1000             # the bridge's own cap (H.EVENTS_READ_MAX)
_DAMAGE_MAX = 500
_SITREP_MAX = 50
_ADVANCE_MAX_SEC = 3600.0      # the bridge's own bound
ADVANCE_UNTIL_ONLY_SEC = 600.0   # wall-clock budget of an advance with no seconds
_INTERRUPTS_MAX = 16
_INTERRUPT = re.compile(r"(player_hit|message|death|arrive|depart|goal|event|collision)"
                        r"|player_hull_below:\d{1,3}(\.\d+)?|death:[^\x00-\x1f\x7f]{1,64}")
# Trace files the bridge writes (fsoharness.lua H.flush_trace): trace-NNNN.txt in its channel
# folder, at most TRACE_FILES of them, one JSON checkpoint per line.
TRACE_FILES = 240              # = the bridge's H.TRACE_MAX_CHUNKS
_TRACE_FILE_CAP = 16 * 1024 * 1024
_AFTER_ALL = 2 ** 62           # events_from_files' gap_last when everything after a point is lost
# The bridge's on-disk copy of its event log (fsoharness.lua flush_evfile): events-NNNN.txt in
# the channel folder, at most EVENT_FILES of them, one JSON record per line; read once the engine
# is gone.
EVENT_FILES = 200              # = the bridge's H.EVFILE_MAX_CHUNKS
EVENT_CHUNK = 500              # = the bridge's H.EVFILE_CHUNK (records in each full file)
_EVENT_FILE_CAP = 16 * 1024 * 1024
_LIST_CAP = 50                 # ship names listed per difference
TRACE_NOTE = ("checkpoints hash every ship's position (to 0.1 m), hull and shields (to 0.1) and "
              "the goal states once per mission second; two runs agree at a second when the "
              "hashes match. A difference smaller than the rounding can still grow into one "
              "later, so the first differing second is where the runs had visibly parted, "
              "not necessarily where they started to")


def _clip(text: str, n: int = 200) -> str:
    """Return caller text clipped for an error message."""
    return text if len(text) <= n else text[:n] + "..."


def _require_observe(sid: str) -> session.Session:
    """Return the running game session; refuse one whose bridge predates these commands."""
    sess = game._require_game(sid)
    if not sess.switches.get("observe"):
        raise HarnessError(EXIT_REFUSED, f"session {sid} was launched by an fsoctl whose bridge "
                           "has no observation commands", "stop it and launch it again")
    return sess


def events(sid: str, since: int = 0, limit: int = 200, kinds: list[str] | None = None) -> dict:
    """Return the event log from cursor `since` (0: the oldest kept): {"events", "next", "first",
    "dropped"}. Pass `next` back as `since` to read only what is new. dropped: records after
    `since` were pushed out (the log keeps the newest 20,000). When the engine is no longer
    running, the records come from the copy the bridge wrote to disk (events_from_files). That
    copy starts at record 1 unless a write failed, so there `since=0` also reports records
    lost before the first one kept; the live log's oldest kept record is never a loss.
    "not_recorded" {kind: why}, when there is any, names the kinds asked for that this session
    could not write, or not all of (the reason says which): one of those missing here does not
    mean it did not happen (issue #105). "bridge_faults" {place: error}: the bridge itself failed,
    so a record of any kind may be missing."""
    if since < 0 or not 1 <= limit <= _EVENTS_MAX:
        raise HarnessError(EXIT_USAGE, f"since must be >= 0 and limit 1..{_EVENTS_MAX}",
                           "pass the previous reply's next as since")
    sess = session.load(sid)
    if sess.kind == "game" and not launcher.alive(sess):   # engine gone (stopped or crashed)
        return events_from_files(sid, since, limit, kinds)
    _require_observe(sid)
    args: dict[str, Any] = {"since": since, "limit": limit}
    if kinds:
        args["kinds"] = list(kinds)
    return _say_not_recorded(game.call(sid, "events", args, timeout=_READ_TIMEOUT), kinds)


def _say_not_recorded(reply: dict, kinds: list[str] | None = None,
                      standalone: bool = False) -> dict:
    """Replace the reply's "cover" (what the session's log rests on, from the bridge or the run's
    "mission" record) with "not_recorded" when it names a kind the session could not write, and
    with "bridge_faults" ({place: error}) when the bridge failed in the run, or among the records
    read: any record may be missing then, whichever kinds were asked for (issue #105). They come
    in the live reply's cover, or as "faults" from the disk copy."""
    from . import checks  # noqa: PLC0415 - checks imports this module
    cover = reply.pop("cover", None)
    missing = checks.unwritten(cover, kinds, standalone)
    if missing:
        reply["not_recorded"] = missing
    faults = reply.pop("faults", None) or (isinstance(cover, dict) and cover.get("faults"))
    if faults:
        reply["bridge_faults"] = faults
    return reply


def _events_file_lines(sid: str, base: Path, n: int) -> list[str] | None:
    """Return events-NNNN.txt's lines, or None when the file does not exist. Read through safefs
    (the engine wrote it); a link or non-file there is refused."""
    try:
        data, _ = safefs.read(base, f"{paths.CHANNEL_REL}/events-{n:04d}.txt",
                              cap=_EVENT_FILE_CAP)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise HarnessError(EXIT_REFUSED, f"session {sid}: events file {n} is unusable: {e}",
                           "a link or non-file where the bridge writes its events; treat the "
                           "build as suspect") from None
    return data.decode("utf-8", errors="replace").splitlines()


def _note_fault(rec: dict, since: int, run: dict, passed: dict) -> None:
    """Keep the bridge's faults, {place: error}, as the live reply has them: `run`, those of the
    newest run read (a "mission" record starts a run), and `passed`, those among the records from
    `since` on, whichever run they are of."""
    if rec["k"] == "mission":
        run.clear()
    elif rec["k"] == "bridge_fault":
        for kept in (run, passed) if rec["i"] >= since else (run,):
            kept[str(rec.get("where"))] = rec.get("error")


def events_from_files(sid: str, since: int = 0, limit: int = 200,
                      kinds: list[str] | None = None) -> dict:
    """Return the event records a stopped or crashed session's bridge wrote to disk, in the shape
    of events(): records numbered `since` and up, at most `limit`, with "from_files": True and
    "dropped": True when the copy skips records (a write that kept failing) or was cut off at
    its cap (QA WP-3). The copy lags the live log by up to about a REAL second, which under time
    compression is that many mission seconds (issue #14); the bridge writes it before every lua,
    sexp and post_event command, the commands that can end the engine. A standalone runs no
    frames, so its copy is written only when a goal is decided, at 500 records and at the
    mission's end: one that died mid-mission can lack far more. Files are read through
    safefs (the engine wrote them); a line that is not a JSON record is skipped. "not_recorded"
    goes by the newest "mission" record read, so a page that ends before the first has none."""
    sess = session.load(sid)
    if not sess.switches.get("observe"):
        raise HarnessError(EXIT_REFUSED, f"session {sid} was launched by an fsoctl whose bridge "
                           "kept no event log on disk", "nothing to read after it stopped")
    base = session.prefs_dir(sess)
    want = set(kinds) if kinds else None
    out: list[dict] = []
    first = None
    last_i = max(since, 1) - 1          # the live log's records start at 1, and so does `next`
    full = False
    gap = False          # a record number skipped (a lost chunk), or the copy was cut off
    # the highest record number that may be missing (checks: was anything lost after a run's
    # start? issue #67 QA FRW67-2); _AFTER_ALL when the copy stopped taking records
    gap_last = None
    prev = 0             # the log starts at record 1, so records lost before the first one kept
                         # are a gap like any other (they were not flagged when this was None)
    prev_lines = 0       # lines in the last file read
    cover = None         # the newest run's "mission" record read: what the log rests on
    run_faults: dict = {}
    passed_faults: dict = {}
    for n in range(EVENT_FILES):
        if full:                        # limit reached: the later files are not read (TA-18)
            break
        lines = _events_file_lines(sid, base, n)
        if lines is None:
            # the next-to-last file is full but the last never appeared: the copy reached its cap
            # and its "stops here" record never landed (the engine ended first; QA FR7-4)
            cut = n == EVENT_FILES - 1 and prev_lines >= EVENT_CHUNK
            gap, gap_last = gap or cut, _AFTER_ALL if cut else gap_last
            break
        prev_lines = len(lines)
        for line in lines:
            try:
                rec = json.loads(line)
            except channel.BAD_JSON:
                continue
            i = rec.get("i") if isinstance(rec, dict) else None
            # a kind that is no text is a broken line too: a list there would end the `want` lookup
            # below with a TypeError. Skipped, its number counts as missing (issue #93)
            if not isinstance(i, int) or isinstance(i, bool) or not isinstance(rec.get("k"), str):
                continue
            first = i if first is None else min(first, i)
            if i >= since and len(out) >= limit:
                full = True
                break
            # the cap's marker before or in this page: the records after it were not kept, so a
            # page at or past it is short (QA FR7-5; checked after the limit so a marker past the
            # page does not mark this page, FR8-6)
            if rec.get("k") == "events_on_disk_full":
                gap, gap_last = True, _AFTER_ALL
            # a gap counts when a missing number (prev+1 .. i-1) is in the caller's window, and
            # only for records within this page (QA FR6-7, FR7-5)
            if i != prev + 1 and i - 1 >= since:
                gap = True
                gap_last = max(gap_last or 0, i - 1)
            prev = i
            cover = rec if rec["k"] == "mission" else cover
            _note_fault(rec, since, run_faults, passed_faults)
            if i < since:
                continue
            last_i = i
            if want is None or rec.get("k") in want:
                out.append(rec)
    return _say_not_recorded(
        {"events": out, "next": last_i + 1, "first": first if first is not None else 1,
         "dropped": gap, "from_files": True, "gap_last": gap_last, "cover": cover,
         "faults": {**passed_faults, **run_faults}}, kinds,
        sess.role == "standalone")


def damage(sid: str, target: str | None = None, limit: int = 50) -> dict:
    """Return the damage ledger rows (largest total first), optionally for one target ship."""
    _require_observe(sid)
    if not 1 <= limit <= _DAMAGE_MAX:
        raise HarnessError(EXIT_USAGE, f"limit must be 1..{_DAMAGE_MAX}", "e.g. --limit 20")
    args: dict[str, Any] = {"limit": limit}
    if target:
        args["target"] = target
    return game.call(sid, "damage", args, timeout=_READ_TIMEOUT)


def sitrep(sid: str, radius: float = 5000.0, limit: int = 8, protect: str | None = None) -> dict:
    """Return the player's situation (see the module doc), with "not_recorded" as in events()
    for the kinds its `recent` list shows. `protect`, a ship's name: the reply also has the threats
    to that ship under `protect` (issue #96)."""
    _require_observe(sid)
    if radius <= 0 or not 1 <= limit <= _SITREP_MAX:
        raise HarnessError(EXIT_USAGE, f"radius must be > 0 and limit 1..{_SITREP_MAX}",
                           "e.g. --radius 3000 --limit 5")
    args: dict[str, Any] = {"radius": radius, "limit": limit}
    if protect is not None:
        args["protect"] = protect
    r = game.call(sid, "sitrep", args, timeout=_READ_TIMEOUT)
    if protect is not None and "protect" not in r:      # a bridge from before the option
        raise HarnessError(EXIT_REFUSED, "this session's bridge does not know `protect`",
                           "launch a new session")
    # of the kinds its `recent` list shows (the bridge's sitrep handler)
    return _say_not_recorded(r, ["death", "message", "player_lethal_hit", "arrive", "depart"])


def summary(sid: str) -> dict:
    """Return the run's outcome: termination (termination_note: why it may miss the player's
    death or the mission's end), goals, mission time, seed, frames, trace size."""
    _require_observe(sid)
    return game.call(sid, "summary", {}, timeout=_READ_TIMEOUT)


def trace_status(sid: str) -> dict:
    """Return how many trace checkpoints the bridge has taken (checkpoints) and written
    (on_disk, after writing any that waited), and the latest one."""
    _require_observe(sid)
    return game.call(sid, "trace_status", {}, timeout=_READ_TIMEOUT)


def check_interrupts(items: list[str]) -> list[str]:
    """Return the interrupts if each is one the bridge knows, else raise EXIT_USAGE."""
    if len(items) > _INTERRUPTS_MAX:
        raise HarnessError(EXIT_USAGE, f"at most {_INTERRUPTS_MAX} interrupts", "pick the ones "
                           "that matter")
    for it in items:
        if not _INTERRUPT.fullmatch(it):
            raise HarnessError(EXIT_USAGE, f"bad interrupt {_clip(it)!r}",
                               "player_hit, player_hull_below:N, message, death, death:SHIP, "
                               "arrive, depart, goal, event, collision")
    return items


@dataclass
class Advance:
    """One advance: run for `seconds` of mission time and/or until the wait_for condition
    (`until_kind`, `until_value`) holds or an interrupt fires; then pause unless pause_after is
    False. timeout: the wall-clock limit (default seconds * 10 + 30, or 600 with no seconds)."""
    seconds: float | None = None
    until_kind: str | None = None
    until_value: Any = None
    interrupts: list[str] = field(default_factory=list)
    pause_after: bool = True
    timeout: float | None = None


def _until(sid: str | None, kind: str, value: Any) -> dict:
    """Return the bridge's `until` for a wait_for condition, checked as wait_for checks it. No
    check here asks the session (check_wait_name takes sid but does not use it), so
    check_advance runs it with no session, before any engine starts."""
    game.check_wait_kind(kind)
    if kind == "log":
        raise HarnessError(EXIT_USAGE, "advance cannot stop on a log line",
                           "use wait_for for log lines")
    game.check_wait_name(sid, kind, value)
    if kind == "mission_time":
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise HarnessError(EXIT_USAGE, "mission_time needs seconds",
                               "e.g. --until-kind mission_time --until-value 120") from None
    if kind == "collision":   # the bridge counts from its own last contact (H.claim_cond)
        value = "now"
    if kind == "damage":
        value = game.damage_condition(value)
    return {"kind": kind, "value": value}


# How long a cancelled advance's late reply is waited for. The bridge replies once the game has
# paused, which can take up to H.ADVANCE_RESUME_FRAMES (60) frames plus one; 15 s covers that
# down to about 4 frames a second. Below that the reply may come later and is left in the channel
# (harmless: sequence numbers are never reused). Only after a cancel that worked: when the cancel
# failed, no reply can come in time (issue #31 QA CR-2/CR-3/SL-1/SL-4/XFA-3).
_CANCEL_REAP_SEC = 15.0


def _late_advance_note(late: dict | None, cancelled: bool = True) -> str:
    """Words for what a cancelled advance did after all, from its late reply (None: it did not
    come in time). Issue #31 QA XFA-4: the cancel can arrive after the advance stopped for its
    own reason, which its reply keeps."""
    if late is None:
        return (f"cancelled; its reply did not come within {_CANCEL_REAP_SEC:.0f} s, so whether "
                "the game is paused is unknown: check `fsoctl state`")
    if not late.get("ok") or not isinstance(late.get("result"), dict):
        # "cancelled" only when the cancel found it running (QA FR2-3)
        lead = "cancelled; its late reply" if cancelled else "it ended before the cancel"
        return f"{lead}: {late.get('error', 'unreadable')}"
    r = late["result"]
    # "after the timeout:" because the message begins with the timeout's "outcome unknown",
    # which this reply has since answered (QA FR-6)
    return (f"after the timeout: stopped ({r.get('stopped_because')}) at mission time "
            f"{r.get('mission_time')}, paused={r.get('paused')}")


def _cancel_advance(sess: session.Session, err: HarnessError) -> HarnessError:
    """Cancel a timed-out advance in the bridge; return the error to raise, saying what the
    advance did when its late reply says so."""
    seq = err.details["seq"]
    ch = channel.Channel(sess)
    details = dict(err.details)
    hint = ("time compression or a slow machine can make mission seconds long in wall time; "
            "pass a larger timeout")
    try:
        res = game.call(sess.id, "advance_cancel", {"seq": seq}, timeout=5)
    except HarnessError as c:
        return HarnessError(EXIT_TIMEOUT, f"{err.message}; advance_cancel failed too "
                            f"({c.message}); the advance may still be running", hint,
                            details=details)
    cancelled = bool(res.get("cancelled"))
    # Not cancelled: it ended between the last reply check and the bridge reading the cancel
    # (commands are read before timers run), so its reply is on disk already (QA FR-1).
    late, bad = ch.late_reply(seq, _CANCEL_REAP_SEC if cancelled else 2.0)
    if bad:
        details["late_reply"] = bad
        note = ("cancelled" if cancelled
                else f"advance_cancel: {res.get('reason', 'nothing to cancel')}") + \
            f"; its reply could not be read: {bad['error']}"
    elif late is None:
        note = (_late_advance_note(None) if cancelled
                else f"advance_cancel: {res.get('reason', 'nothing to cancel')}")
    else:
        note = _late_advance_note(late, cancelled=cancelled)
        if late.get("ok") and isinstance(late.get("result"), dict):
            # The advance answered after all: its result is here (QA WP-1). Cut short by the
            # cancel, it ran only part of its time, and the rest wants a larger timeout; ended on
            # its own, running it again would run the mission further (QA FR4-3).
            details["late_result"] = _say_not_recorded(late["result"])
            if late["result"].get("stopped_because") in ("cancelled", "expired"):
                hint = ("it ran details.late_result.ran_seconds before the cancel; advance the "
                        "rest with a larger timeout")
            else:
                hint = ("the advance's own reply came after the timeout and is in "
                        "details.late_result; do not repeat the advance to get it")
    return HarnessError(EXIT_TIMEOUT, f"{err.message}; {note}", hint, details=details)


def _advance_budget(seconds: float) -> float:
    """The wall-clock wait advance() allows for `seconds` of mission time when the caller names
    no timeout."""
    return seconds * 10 + 30


# The longest wall-clock wait an advance may ask for: the budget advance() itself picks for the
# longest run. A lower cap refused timeouts smaller than the default. One function for both, so
# a changed default moves the cap with it.
_ADVANCE_TIMEOUT_MAX = _advance_budget(_ADVANCE_MAX_SEC)


def check_advance(req: Advance) -> dict | None:
    """Return the bridge's `until` (None without until_kind), or raise for what can be told
    wrong without a session: no seconds and no until, seconds not a number in (0, max],
    interrupts not a list of known ones, pause_after not a bool, a timeout not a positive
    number, an until condition wait_for would refuse (kind, value, name). A scenario checks its
    advance steps with it before the engine starts (#85)."""
    if req.seconds is None and req.until_kind is None:
        raise HarnessError(EXIT_USAGE, "give seconds, an until condition, or both",
                           "e.g. advance <id> --seconds 10")
    seconds_ok = isinstance(req.seconds, int | float) and not isinstance(req.seconds, bool)
    if req.seconds is not None and not (seconds_ok and 0 < req.seconds <= _ADVANCE_MAX_SEC):
        raise HarnessError(EXIT_USAGE, f"seconds must be a number in (0, {_ADVANCE_MAX_SEC:.0f}]",
                           "split a longer run into several advances")
    if not isinstance(req.interrupts, list):
        raise HarnessError(EXIT_USAGE, "interrupts is a list", 'e.g. ["player_hit"]')
    check_interrupts(req.interrupts)
    # the bridge reads anything but a literal false as true ("false" would still pause)
    if not isinstance(req.pause_after, bool):
        raise HarnessError(EXIT_USAGE, "pause_after must be true or false",
                           f"got {req.pause_after!r}")
    timeout_ok = isinstance(req.timeout, int | float) and not isinstance(req.timeout, bool)
    # finite and capped: every wait is bounded (Power of Ten rule 2; JSON allows Infinity, W85-2)
    if req.timeout is not None and not (timeout_ok and 0 < req.timeout <= _ADVANCE_TIMEOUT_MAX):
        raise HarnessError(EXIT_USAGE, f"timeout must be a number of seconds in "
                           f"(0, {_ADVANCE_TIMEOUT_MAX:.0f}]", f"got {req.timeout!r}")
    return None if req.until_kind is None else _until(None, req.until_kind, req.until_value)


def advance(sid: str, req: Advance) -> dict:
    """Run the mission as `req` says, then pause it. Returns why it stopped, the time it ran,
    the player's hull and shields, counts of what happened by kind, the first 30 events, the
    cursor for `events` and, as there, "not_recorded" and "bridge_faults".

    Refused in multiplayer: pausing there is not one player's choice. The bridge refuses an
    interrupt or a damage condition whose engine hook is not installed in the session. On a
    timeout the advance is cancelled in the bridge and its late reply is reaped.
    """
    sess = _require_observe(sid)
    if sess.role is not None:
        raise HarnessError(EXIT_REFUSED, "advance pauses the game, which a multiplayer session "
                           "cannot do alone", "use wait_for and pilot in a match")
    until = check_advance(req)
    args: dict[str, Any] = {"pause_after": req.pause_after, "interrupts": list(req.interrupts)}
    if req.seconds is not None:
        args["seconds"] = req.seconds
    if until is not None:
        args["until"] = until
    timeout = req.timeout
    if timeout is None:
        timeout = (_advance_budget(req.seconds) if req.seconds is not None
                   else ADVANCE_UNTIL_ONLY_SEC)
    try:
        args["deadline_sec"] = timeout + game._DEADLINE_SLACK_SEC   # the bridge's own bound
        return _say_not_recorded(game.call(sid, "advance", args, timeout=timeout))
    except HarnessError as e:
        if e.code != EXIT_TIMEOUT or e.details.get("fate") != "taken_unknown":
            raise
        raise _cancel_advance(sess, e) from None


# ---- diverge ----------------------------------------------------------------------------------

def read_trace(sid: str) -> list[dict]:
    """Return a session's trace checkpoints in order (running or stopped, while its run folder
    lasts). On a running session the files lag by up to about a real second (issue #14):
    trace_status writes the waiting ones and reports on_disk. Files are read through safefs: the
    engine writes them."""
    base = session.prefs_dir(session.load(sid))
    out: list[dict] = []
    for i in range(TRACE_FILES):
        rel = f"{paths.CHANNEL_REL}/trace-{i:04d}.txt"
        try:
            data, _ = safefs.read(base, rel, cap=_TRACE_FILE_CAP)
        except FileNotFoundError:
            break
        except OSError as e:
            raise HarnessError(EXIT_REFUSED, f"session {sid}: trace file {i} is unusable: {e}",
                               "a link or non-file where the bridge writes its trace; treat the "
                               "build as suspect") from None
        for line in data.decode("utf-8", errors="replace").splitlines():
            try:
                cp = json.loads(line)
            except channel.BAD_JSON:
                continue
            if isinstance(cp, dict) and isinstance(cp.get("k"), int) and isinstance(
                    cp.get("h"), str):
                out.append(cp)
    return out


def _key(cp: dict) -> tuple:
    """Return the alignment key of a checkpoint: (run epoch, mission second)."""
    epoch = cp.get("epoch")
    return (epoch if isinstance(epoch, int) else 0, cp["k"])


def first_divergence(trace_a: list[dict], trace_b: list[dict]) -> dict:
    """Compare two traces second by second; return what matched and where they first differ."""
    ka = {_key(c): c for c in trace_a}
    kb = {_key(c): c for c in trace_b}
    common = ka.keys() & kb.keys()
    out: dict[str, Any] = {"checkpoints": {"a": len(ka), "b": len(kb), "common": len(common)},
                           "diverged": None, "first": None, "same_until": None,
                           "first_unpaired": None}
    def name_unpaired(key: tuple) -> None:
        out["first_unpaired"] = {"epoch": key[0], "second": key[1],
                                 "only_in": "a" if key in ka else "b"}

    unpaired = sorted(ka.keys() ^ kb.keys())
    if unpaired:            # the earliest second only one run recorded, wherever it lies
        name_unpaired(unpaired[0])
    if not common:
        return out
    # "The same until" is an unbroken stretch of compared seconds, from the first one both runs
    # have. A second only one of them has AFTER that (a run that restarted, a checkpoint lost to
    # a failed write, a second a long frame jumped over) was never compared, so the stretch
    # ends there; the comparison of the paired seconds goes on. Before the first paired second
    # it is only a run that began recording earlier, and nothing is claimed about it.
    # first_unpaired names the second that ended the stretch when one did (the reader's
    # question is why "the same until" stops where it does), else the earliest one.
    unbroken, paired_seen, hole = True, False, None
    for key in sorted(ka.keys() | kb.keys()):
        if key not in common:
            if unbroken and paired_seen:
                unbroken, hole = False, key
            continue
        paired_seen = True
        if hole is not None:        # a paired second follows it: a hole, not the longer run's tail
            name_unpaired(hole)
            hole = None
        a, b = ka[key], kb[key]
        if a["h"] == b["h"] and a.get("mission") == b.get("mission"):
            if unbroken:
                out["same_until"] = {"epoch": key[0], "second": key[1]}
            continue
        sa = a.get("ships") if isinstance(a.get("ships"), dict) else {}
        sb = b.get("ships") if isinstance(b.get("ships"), dict) else {}
        differ = sorted(n for n in sa.keys() & sb.keys() if sa[n] != sb[n])
        only_a, only_b = sorted(sa.keys() - sb.keys()), sorted(sb.keys() - sa.keys())
        out["diverged"] = True
        out["first"] = {"epoch": key[0], "second": key[1], "mission_time_a": a.get("t"),
                        "mission_time_b": b.get("t"), "ships_differ": differ[:_LIST_CAP],
                        "ships_differ_total": len(differ), "only_in_a": only_a[:_LIST_CAP],
                        "only_in_a_total": len(only_a), "only_in_b": only_b[:_LIST_CAP],
                        "only_in_b_total": len(only_b),
                        "goals_or_mission_differ": not (differ or only_a or only_b)}
        return out
    out["diverged"] = False
    return out


def _as_float(text: str | None) -> float | None:
    """Return `text` as a number, or None when it is not one (so "0.016" equals "0.0160")."""
    try:
        return float(text) if text is not None else None
    except ValueError:
        return None


def _fixed_dt(extra_args: list) -> str | None:
    """Return the value given after -fixed_dt in a session's extra engine arguments, or None."""
    args = [str(a) for a in extra_args or []]
    for n, a in enumerate(args[:-1]):
        if a.lower() == "-fixed_dt":
            return args[n + 1]
    return None


_WRITE_WAIT = 3.0               # seconds diverge waits for a running bridge to write its trace


def _write_waiting_trace(sid: str) -> None:
    """Have a running session's bridge write the checkpoints waiting for its paced write (issue
    #14: up to about a real second of them), so diverge does not read them as missing (QA
    XFK-2). A stopped session wrote them as it stopped. Best effort: a session that does not
    answer is read as it is, and its shorter tail shows in first_unpaired."""
    try:
        # alive() inside the try: its scope query can time out (QA WP14-4)
        sess = session.load(sid)
        if not launcher.alive(sess):
            return
        # a bridge that has not beaten lately (loading, hung) would only cost the wait; a short
        # timeout, since this is best effort and a held replay command can queue it (QA FR14-3)
        hb = channel.Channel(sess).heartbeat()
        if not hb or hb.get("age_sec", channel.STALE_SEC + 1) > channel.STALE_SEC:
            return
        game.call(sid, "trace_status", {}, timeout=_WRITE_WAIT)
    except (HarnessError, OSError, subprocess.SubprocessError):
        return          # deliberate: the files are still read; see the docstring


def diverge(sid_a: str, sid_b: str) -> dict:
    """Compare two sessions' traces; return first_divergence's answer plus each run's seed."""
    seeds = {}
    for name, sid in (("a", sid_a), ("b", sid_b)):
        seeds[name] = session.load(sid).switches.get("seed")
        _write_waiting_trace(sid)
    out = {"a": sid_a, "b": sid_b, "seeds": seeds,
           **first_divergence(read_trace(sid_a), read_trace(sid_b)), "note": TRACE_NOTE}
    # Without a fixed timestep each run takes its checkpoint on the first frame of the second,
    # which falls at a different moment in each, so moving ships hash differently from timing
    # alone (measured 2026-12-06: two seed-4242 runs "differed" at second 2, sampled 26 ms apart;
    # issue #2). Comparing positions moved to a common time was rejected: such runs also part for
    # real within seconds (frame drawing and the AI share one random stream), so it would buy
    # little; the fixed step (FSO #7897) is what makes the hash exact.
    reps = [launcher._repeatability(session.load(s)) or {} for s in (sid_a, sid_b)]
    levels = [r.get("level") for r in reps]
    off = [r.get("hooks_off") for r in reps]
    if isinstance(off[0], list) and isinstance(off[1], list) and set(off[0]) != set(off[1]):
        # what a run is handed decides more than its records: the run epoch follows On Mission
        # About To End and Lua's reseeding follows On Load Complete, so two runs with
        # different lists can part for that alone (QA HF-9; compare and replay say the same)
        out["hooks_note"] = ("the runs were not handed the same engine hooks ("
                             + ", ".join(sorted(set(off[0]) ^ set(off[1])))
                             + " in one run only): a difference may come from that alone")
    # exact only when both runs stepped the same fixed amount (QA FR2-7)
    steps = [_fixed_dt(session.load(s).extra_args) for s in (sid_a, sid_b)]
    same_step = _as_float(steps[0]) is not None and _as_float(steps[0]) == _as_float(steps[1])
    out["comparable"] = levels == ["fixed_step", "fixed_step"] and same_step
    first = out.get("first")
    if isinstance(first, dict) and isinstance(first.get("mission_time_a"), (int, float)) \
            and isinstance(first.get("mission_time_b"), (int, float)):
        first["sample_skew_sec"] = float(round(abs(first["mission_time_a"]
                                                   - first["mission_time_b"]), 3))
    if levels == ["fixed_step", "fixed_step"] and None in (_as_float(steps[0]),
                                                           _as_float(steps[1])):
        out["comparable_note"] = (f"-fixed_dt was given without a numeric step ({steps[0]} / "
                                  f"{steps[1]}), so the runs' steps cannot be compared")
    elif levels == ["fixed_step", "fixed_step"] and not same_step:
        out["comparable_note"] = (f"both runs had a fixed timestep, but not the same one "
                                  f"({steps[0]} / {steps[1]}): their seconds hold different "
                                  "numbers of steps, so they cannot match exactly")
    elif not out["comparable"]:
        out["comparable_note"] = (
            f"these runs had no fixed timestep (repeatability level {levels[0]} / {levels[1]}), "
            "so each sampled its checkpoints at a different moment within the second; a difference "
            "may come from that alone (see first.sample_skew_sec). The hash is exact only with "
            "-headless -fixed_dt")
    if seeds["a"] != seeds["b"] or not seeds["a"]:
        out["warning"] = ("the runs had different seeds, or none, so they were never expected to "
                          "match; launch both with the same --seed")
    return out


def trace_diff_or_error(sid_a: str, sid_b: str) -> dict:
    """diverge() for compare's result: a failure becomes {"error": ...}, never the run's."""
    try:
        return diverge(sid_a, sid_b)
    except HarnessError as e:
        return {"error": e.message}


# ---- command line -----------------------------------------------------------------------------

def _cfg_events(p: argparse.ArgumentParser) -> None:
    """Add the `events` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--since", type=int, default=0, help="cursor: the previous reply's next")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--kinds", help="comma-separated kinds, e.g. death,message,goal")


@register("events", "read the bridge's event log (deaths, damage, messages, goals...)",
          _cfg_events)
def _cli_events(args: argparse.Namespace) -> dict:
    """CLI wrapper for events()."""
    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds else None
    return events(args.id, args.since, args.limit, kinds)


def _cfg_bridge_info(p: argparse.ArgumentParser) -> None:
    """Add the `bridge_info` verb's arguments."""
    p.add_argument("id")


@register("bridge_info", "the loaded bridge: its version and which engine hooks it installed",
          _cfg_bridge_info)
def _cli_bridge_info(args: argparse.Namespace) -> dict:
    """CLI wrapper for launcher.bridge_info(); the hooks map says, per hook, installed, "not in
    this build" (the engine's own list), "not found in this build's file" (a scan's miss), "not
    listed by the harness", or why it failed."""
    return launcher.bridge_info(args.id)


def _cfg_damage(p: argparse.ArgumentParser) -> None:
    """Add the `damage` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--target", help="only damage done to this ship")
    p.add_argument("--limit", type=int, default=50)


@register("damage", "who damaged whom, with what, in this run of the mission", _cfg_damage)
def _cli_damage(args: argparse.Namespace) -> dict:
    """CLI wrapper for damage()."""
    return damage(args.id, args.target, args.limit)


def _cfg_sitrep(p: argparse.ArgumentParser) -> None:
    """Add the `sitrep` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--radius", type=float, default=5000.0, help="hostiles within this range (m)")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--protect", metavar="SHIP", help="also the threats to this ship: weapons "
                   "homing on it and every ship but yours targeting it, whatever its team")


@register("sitrep", "the player's situation: hull, threats, incoming weapons, goals", _cfg_sitrep)
def _cli_sitrep(args: argparse.Namespace) -> dict:
    """CLI wrapper for sitrep()."""
    return sitrep(args.id, args.radius, args.limit, args.protect)


def _cfg_id(p: argparse.ArgumentParser) -> None:
    """Add a lone session id argument."""
    p.add_argument("id")


@register("summary", "the run's outcome (FSO -sim_result shape)", _cfg_id)
def _cli_summary(args: argparse.Namespace) -> dict:
    """CLI wrapper for summary()."""
    return summary(args.id)


@register("trace_status", "how much state-hash trace the bridge has taken and written",
          _cfg_id)
def _cli_trace_status(args: argparse.Namespace) -> dict:
    """CLI wrapper for trace_status()."""
    return trace_status(args.id)


def _cfg_advance(p: argparse.ArgumentParser) -> None:
    """Add the `advance` verb's arguments."""
    p.add_argument("id")
    p.add_argument("--seconds", type=float, help="mission seconds to run")
    p.add_argument("--until-kind", help="stop when this wait_for condition holds: its kind")
    p.add_argument("--until-value", help="... and its value (a name, seconds, Goal=status)")
    p.add_argument("--interrupt", action="append", default=[],
                   help="stop early on: player_hit, player_hull_below:N, message, death[:SHIP], "
                   "arrive, depart, goal, event, collision (repeatable)")
    p.add_argument("--no-pause", action="store_true", help="leave the game running afterwards")
    p.add_argument("--timeout", type=float, help="wall-clock limit (default seconds*10+30)")


@register("advance", "run the mission for N seconds or until something happens, then pause",
          _cfg_advance)
def _cli_advance(args: argparse.Namespace) -> dict:
    """CLI wrapper for advance()."""
    if (args.until_kind is None) != (args.until_value is None):
        raise HarnessError(EXIT_USAGE, "--until-kind and --until-value go together",
                           "e.g. --until-kind destroyed --until-value 'Alpha 2'")
    return advance(args.id, Advance(args.seconds, args.until_kind, args.until_value,
                                    args.interrupt, not args.no_pause, args.timeout))


def _cfg_diverge(p: argparse.ArgumentParser) -> None:
    """Add the `diverge` verb's arguments."""
    p.add_argument("a")
    p.add_argument("b")


@register("diverge", "find the first mission second at which two runs' states differ",
          _cfg_diverge)
def _cli_diverge(args: argparse.Namespace) -> dict:
    """CLI wrapper for diverge()."""
    return diverge(args.a, args.b)

