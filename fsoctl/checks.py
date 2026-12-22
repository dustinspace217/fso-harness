"""Check verdicts (issue #67): a list of expectations evaluated over a session's event log, with one
verdict for the run: passed, failed or inconclusive.

WHY: without this an agent holds every expectation in its own context, polls `events`, and judges
the run itself, on every run and every replay (token cost). And a check that did not pass is not
always a failure: when the thing that should have set it off never happened, the run says
nothing either way. "inconclusive" names that case.

A check file is a JSON list (at most MAX_CHECKS) of objects:
  {"name": "...",                        what the reply calls it
   "expect" | "forbid": MATCHER,         exactly one of the two
   "after": MATCHER,                     optional: the window opens just after its first match
   "within": seconds,                    optional: the window's length in mission seconds
   "unless_seen": MATCHER}               optional: a match in the window waives the check
A MATCHER is {"kind": <record kind>, <field>: <value>, ...}: a record of that kind whose fields
equal every value given. Kinds, fields and value types are checked against RECORD_FIELDS, so a
misspelled kind or field, or a value of a type the field never holds, is refused rather than
read as "never matched" (QA CR67-3, WP67-2). tests/test_checks_unit.py compares the table with
the bridge's literal log_event tables and its campaign and damage records.

Only the current run's records count: those from the last "mission" record on (a restart starts
a new run). A log with no "mission" record holds no run that can be judged: every check is
inconclusive (QA CR67-1, CR67-4). The window is by log order: from the record after the `after`
match (or after the run's "mission" record) on, while its mission time is within `within` of
the window's start (QA CR67-2).

Per check:
  after given and never seen            inconclusive
  unless_seen seen in the window        inconclusive (waived)
  expect: a match in the window         passed
          none, the window is over      failed   (over: the run passed its end, or ended)
          none, the window is not over  inconclusive
  forbid: a match in the window         failed
          none, the window is over      passed
          none, the window is not over  inconclusive
Every verdict is inconclusive when records after the run's start were lost (a later run's start
may be among them; QA WP67-1). A verdict that rests on a record NOT being seen (expect failed,
forbid passed, a seen hit whose waiver or window start might be missing) is inconclusive when the
engine stopped before the run's mission_end reached its disk copy, unless it ended cleanly (a
stop, or its own exit with code 0) after a closing look that nothing later followed (a crash:
the disk copy lags up to about a real second; QA CR67-5/6, WP67-6, FRW67-4). The run's verdict
is failed if any check failed, else inconclusive
if any was, else passed; `first_unmet` names the first check with the run's verdict (QA CR67-9);
`final` says the verdict can no longer change. A failed check is a finding, not a failure of the
command: exit 0 (project rule).

Nothing is decided by the absence of a record the session could not have written (issue #83: a
`forbid damage` passed on a multiplayer client, where the engine never runs On Ship Damage). The
run's "mission" record says what the bridge had to go on: `hooks`, the status of each optional
engine hook; `mp`, the engine's answer for this machine's part in the game; `poll_events`,
whether event states were compared. _cannot_record reads them and the run's own notices. Not
seen, and inconclusive with the reason:
  a kind written from a hook that is not installed (_HOOK_OF);
  damage, and builtin messages, on a machine the engine does not tell of them (_TOLD_AS);
  a goal or event after a mission_end with no "final_look" record (what was decided after
    the bridge's last once-a-second pass is logged only by that look);
  an event whose name the bridge cannot read or that shares its name with an earlier event, and
    any event (no name given) when the run has an events_unwatched notice;
  a kind written by a part of the bridge that failed in this run (its "bridge_fault" record).
The same for a check whose `unless_seen` names such a kind, whatever was seen (the waiver may
have happened unseen), and for one whose `after` does when nothing of it was seen, when no hit
was seen, when the window has a length (`within`), or when the only waivers recorded lie at or
before the seen `after`: an `after` nobody saw could only open the window sooner. (A missing
last look is not such a doubt: what it hides came after every goal and event record in the
log, so a seen `after` is the first.) A record that WAS seen still decides. A "mission" record
without `hooks`, `mp` and `poll_events` (a bridge older than this rule) supports no absence of
a hook's kind, of an event, or of a goal after the mission's end. A "mission" or "lua_seeded"
matcher is refused (_OUTSIDE_RUN): a run is judged from the record after its own "mission"
record, and "lua_seeded" is written at the load, before that.
"""
import argparse
import json
import math
import os
import stat
from dataclasses import dataclass, field

from . import channel, features, game, launcher, observe, session
from .cli import register
from .errors import EXIT_FAILED, EXIT_REFUSED, EXIT_USAGE, HarnessError

MAX_CHECKS = 200
MAX_FILE_BYTES = 1024 * 1024
_PAGE = observe._EVENTS_MAX
# The disk copy holds at most EVENT_FILES chunks of up to twice EVENT_CHUNK records (a chunk
# grows while its writes fail); the live log keeps fewer. Twice that many pages is never needed
# by a real log, so more is a broken cursor (QA CR67-14).
_MAX_PAGES = 2 * (observe.EVENT_FILES * 2 * observe.EVENT_CHUNK) // _PAGE + 2
_KEYS = {"name", "expect", "forbid", "after", "within", "unless_seen"}
_MATCHERS = ("expect", "forbid", "after", "unless_seen")
# Kinds always read, whatever the checks name: a run's start and end, a clean stop's look, the
# run's last look (_unlooked), its notices of events it could not watch (_unwatched) and of
# faults of the bridge itself (_faulted).
# (Losses are located by the reader itself, see _read_all, not by marker records: QA FRW67-3.)
_RUN_KINDS = ("mission", "mission_end", "closing_look", "final_look", "events_unwatched",
              "bridge_fault")

# Field types: S a string, N a number, B true or false, T true only (absent when false), a tuple
# the strings it can be, X not matchable (an object or a list).
S, N, B, T, X = "string", "number", "true or false", "true (absent when false)", None
_LOOK = {"first_look": T, "final_look": T, "closing_look": T}
# Every record kind the bridge logs and its fields (besides i, k, f, t).
RECORD_FIELDS = {
    "arrive": {"ship": S},
    "bridge_fault": {"where": S, "error": S},
    "campaign": {"screen": S, "campaign": S, "mission": S, "previous": S, "next": S,
                 "ships": X, "weapons": X, "allowed_ships": X, "allowed_weapons": X,
                 "pools_note": S},
    "claims_reset": {"live": N},
    "closing_look": {"mission_time": N, "state": S},
    "collision": {"direction": X, "other": S, "other_kind": S},
    "damage": {"target": S, "attacker": S, "source": S, "weapon": S, "hull": N, "shield": N,
               "hits": N, "lethal": N, "first_n": N, "sec": N},
    "death": {"killer": S, "killer_kind": S, "ship": S, "weapon": S},
    "depart": {"method": S, "ship": S},
    "event": {"name": S, "status": ("true", "false", "pending"),
              "was": ("true", "false", "pending"), **_LOOK},
    "events_on_disk_full": {"records": N},
    "events_unwatched": {"count": N, "name": S, "reason": S, "names": X, "more": T},
    "events_write_failed": {"chunk": N, "records": N},
    "expired": {"cmd": S, "seq": N},
    "final_look": {},
    "goal": {"name": S, "status": ("complete", "failed", "incomplete", "unknown"),
             "was": ("complete", "failed", "incomplete", "unknown"), **_LOOK},
    "hold_expired": {"seq": N},
    "hold_released_by_time": {"hold_t": N, "seq": N},
    "hold_released_late": {"epoch": N, "run_epoch": N, "seq": N},
    "hud": {"text": S},
    "lua_seeded": {"seed": N},
    "message": {"builtin": B, "name": S, "sender": S, "text": S},
    "mission": {"epoch": N, "mission": S, "seed": N, "hooks": X, "mp": S, "poll_events": B},
    "mission_end": {},
    "player_lethal_hit": {"attacker": S, "source": S, "via": S, "weapon": S},
    "state": {"from": S, "to": S},
    "subsystem": {"ship": S, "subsystem": S},
    "trace_full": {"checkpoints": N},
    "trace_write_failed": {"checkpoints": N, "chunk": N},
}


# The engine hook that writes each record kind. A kind in neither this table nor _OUTSIDE_RUN is
# written by the bridge's own frames and commands (or, for collision, by a table hook that is
# not on the launch's list of optional hooks), whatever the build;
# tests/test_checks_unit.py lists those by name and holds this table to the
# bridge's H.HOOK_FNS. Two of them still lean on a hook at the mission's end: see _unlooked.
_HOOK_OF = {"arrive": "On Ship Arrive", "damage": "On Ship Damage",
            "death": "On Ship Death Started", "depart": "On Ship Depart",
            "hud": "On HUD Message Received", "message": "On Message Received",
            "mission_end": "On Mission About To End", "player_lethal_hit": "On Ship Damage",
            "subsystem": "On Subsystem Destroyed"}
# Kinds whose records cannot lie inside the run judged (its own first record; a record written
# before that one), and why a matcher of one is refused.
_OUTSIDE_RUN = {
    "mission": 'a "mission" record starts a run and the window starts at its own mission record, '
               "after it, so this can never match (the reply's `run` names the run judged)",
    "lua_seeded": 'a "lua_seeded" record is written at the load, before the "mission" record '
                  "of the run it seeds, so it is never inside that run (the seed is in the "
                  "reply of `summary` and in the run's mission record)"}
# Kinds a machine is told of only in some parts of a multiplayer game: kind -> the `mp` values
# under which its records are complete.
#   damage: the engine applies ship damage, and so runs On Ship Damage, only in single player
#     and on the machine that runs the game (the hook's own description, global_hooks.cpp;
#     measured on a host and on a client, probe-results section 32). The bridge's H.damage_blind
#     is the same rule (a test compares the two). A player who hosts a game on a standalone
#     server is MULTIPLAYER_HOST: a client by this rule. The standalone itself is
#     MULTIPLAYER_MASTER and its log holds the damage (measured, section 32), but it runs no
#     bridge frames, so it compares no event states and takes no last look at goals (its goals
#     come from a hook, issue #89): judge() refuses its session.
#   message: a builtin message is queued on a machine only when it is for everyone or for its
#     own player, and the master forwards four builtin kinds only (missionmessage.cpp;
#     multi_message_should_broadcast, multiutil.cpp). What the mission sends goes to every
#     machine of a cooperative game, so a matcher that pins "builtin": false is exempt. Not
#     known from the log, and so still decided: a mission message given a team in a
#     team-versus-team game is dropped on the other team's machines (message_filter_multi).
# Not here, and decided on any machine: arrive and death (measured on a client), subsystem (the
# packet calls the same function, multimsgs.cpp; not measured) and depart (a client's own
# warp-out, which the packet starts; not measured, and it can differ where the client's copy of
# the ship is dying or disabled: shipfx.cpp). Section 32 lists both as not measured.
_ALONE = ("SINGLEPLAYER",)
_TOLD_AS = {"damage": (*_ALONE, "MULTIPLAYER_MASTER"),
            "player_lethal_hit": (*_ALONE, "MULTIPLAYER_MASTER"), "message": _ALONE}
_NO_COVER = ("this run's record does not say what the session could record (an older bridge "
             "wrote it): launch a new session")
# string.lower() in the bridge folds ASCII only (the C locale), as the engine's lookup does
_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def _untold(m: dict, mp: str) -> str | None:
    """Return why a machine whose part in the game is `mp` is not told of everything matcher `m`
    asks for (_TOLD_AS), or None when it is."""
    kind = m["kind"]
    if mp in _TOLD_AS.get(kind, (mp,)) or (kind == "message" and m.get("builtin") is False):
        return None
    if kind == "message":
        return (f"the session could not have recorded every message record: its part in the "
                f"game is {mp}, and in a multiplayer game a machine is sent only some builtin "
                'messages; those the mission sends ("builtin": false) go to every machine of a '
                "cooperative game, though one whose player is dead or has lost communications "
                "drops them")
    return (f"the session could not have recorded a {kind} record: its part in the game is {mp}, "
            "and the engine applies damage only in single player and on the machine that runs a "
            "multiplayer game (MULTIPLAYER_MASTER)")


def _unlooked(run: list) -> str | None:
    """Return why this run's log may lack a goal or event change, or None. A change after the
    bridge's last once-a-second pass (the mission's last second, or last few in a mission of
    very many events, and everything from the player's death on: the bridge's comment on its
    last look) is logged only by its final look, which runs from On State End once the mission
    has ended and leaves a "final_look" record. A run with a mission_end and no such record had
    no look (the hook is missing, the engine died right after the end) or was written by a
    bridge older than the record. Only the run's END is in doubt here: see _cannot_record's
    `tail`."""
    if not any(r.get("k") == "mission_end" for r in run) or any(
            r.get("k") == "final_look" for r in run):
        return None
    if "poll_events" not in run[0]:
        return _NO_COVER           # a bridge older than the record: its look left none
    hooks = run[0].get("hooks")
    status = hooks.get("On State End", "installed") if isinstance(hooks, dict) else "installed"
    return ("the mission ended and the log holds no record of the bridge's last look at goals "
            "and events, so one decided after its last once-a-second pass (the mission's last "
            "seconds; everything after the player's death) may be missing"
            + ("" if status == "installed" else f" (On State End: {status})"))


def _unwatched(m: dict, run: list) -> str | None:
    """Return why the bridge did not watch the event(s) that matcher `m` (kind "event") asks
    about in this run, or None when it did: event states were not compared at all
    (`poll_events`); the name cannot go into the sexp that reads a status
    (game.bridge_reads_name; the bridge passes such an event over); the name is shared, and
    the engine answers for the first event of a name only (the run's events_unwatched notice
    lists the shared names); or, with no name given, the run has any such notice."""
    polled = run[0].get("poll_events")
    if polled is not True:
        return _NO_COVER if polled is None else (
            "event states were not compared in this session (it was started without poll_events)")
    name = m.get("name")
    notes = [r for r in run if r.get("k") == "events_unwatched"]
    if name is None:
        if not notes:
            return None
        # a run can hold two notices (unreadable names, shared names): count both
        total = sum(n["count"] for n in notes
                    if isinstance(n.get("count"), int) and not isinstance(n["count"], bool))
        return (f"{total} event(s) of this mission could not be watched (the first: "
                f"{notes[0].get('name')!r}: {notes[0].get('reason')}), so no record is not no "
                "event")
    if not game.bridge_reads_name(name):
        return (f"the bridge cannot read the status of an event with the name {name!r} (it "
                "cannot go into a sexp), so it is never in the log")
    return _shared_name(name, notes)


def _shared_name(name: str, notes: list) -> str | None:
    """Return why an absence says nothing about the event named `name`, going by the run's
    events_unwatched notices: one of them lists it among the names more than one event has (the
    bridge folds ASCII case, as the engine's lookup does), or had to cut its list short."""
    key = name.translate(_ASCII_LOWER)
    for note in notes:
        names = note.get("names")
        if not isinstance(names, list):
            continue
        if any(isinstance(n, str) and n.translate(_ASCII_LOWER) == key for n in names):
            return (f"more than one event of this mission is named {name!r}, and the engine "
                    "answers for the first only: the others are never in the log")
        if note.get("more") is True:
            return ("this mission has more shared names than its notice lists, so whether "
                    f"{name!r} is one of them is not known")
    return None


def _faulted(kind: str, run: list) -> str | None:
    """Return why records of `kind` may be missing because the bridge itself failed in this run, or
    None. The bridge catches an error in its own code and goes on; the record it was writing is
    lost. Its "bridge_fault" record says `where` (H.record_fault)."""
    for r in run:
        where = r.get("where") if r.get("k") == "bridge_fault" else None
        if where is None:
            continue
        if (where in ("run", _HOOK_OF.get(kind))           # a hook writes its own kinds
                or (where == "collision" == kind)
                or (where == "look" and kind in ("goal", "event"))
                # what no hook writes comes from the frame; so does the last of the damage, which is
                # summed over a second, and at a mission's end the end hook writes that
                or (where == "frame" and (kind not in _HOOK_OF or kind == "damage"))
                or (where == _HOOK_OF["mission_end"] and kind == "damage")):
            return (f"the harness's bridge met an error where it writes {kind} records ({where}: "
                    f"{r.get('error')}), so one may be missing: report it")
    return None


def _cannot_record(m: dict | None, run: list, tail: bool = True) -> str | None:
    """Return why the session could not have written, in this run, every record matcher `m` asks
    for, or None when it could (and for no matcher). run[0] is the run's "mission" record, which
    carries what the bridge had to go on (module docstring, issue #83).

    tail=False asks only about doubts that reach the whole run, leaving out the one that
    concerns its end alone (_unlooked). WHY: a missing last look hides what came after the
    bridge's last pass, and every goal and event record in the log was written by a pass, so
    it can never hide an `after` earlier than one that was seen (QA WP-2, FS-4)."""
    if m is None:
        return None
    kind = m["kind"]
    hook = _HOOK_OF.get(kind)
    if hook is not None:
        hooks, mp = run[0].get("hooks"), run[0].get("mp")
        if not isinstance(hooks, dict) or not isinstance(mp, str):
            return _NO_COVER
        if hooks.get(hook) != "installed":
            return (f"the session could not have recorded a {kind} record: the {hook} hook is "
                    f"not installed ({hooks.get(hook, 'not known to its bridge')})")
        return _untold(m, mp) or _faulted(kind, run)
    if kind in ("goal", "event"):
        return (_unlooked(run) if tail else None) or (
            _unwatched(m, run) if kind == "event" else None) or _faulted(kind, run)
    return _faulted(kind, run)


# Kinds a standalone server never writes: from the bridge's frames (state, event), or about this
# machine's own player (the hit that kills it, collisions with it).
_NOT_STANDALONE = ("collision", "event", "player_lethal_hit", "state")


def unwritten(cover, kinds=None, standalone: bool = False) -> dict[str, str]:
    """Return {kind: why} for the kinds of record a session could not write, or not all of. For
    the readers of a log (observe.events, sitrep and advance; issue #105), where a kind missing
    from the reply would read as "it did not happen". The reasons are _cannot_record's, so the
    two never disagree; left to `checks` are the doubts about single records (events that share
    a name: the run's events_unwatched record) and about a run's last seconds. `cover` holds
    "hooks", "mp" and "poll_events" as a run's "mission" record does ("mp" is missing before a
    live session's first run: only hooks count then); {} without a cover; one that does not say
    (an older bridge wrote it) leaves every kind `checks` would not decide in doubt. `kinds`:
    only these. A standalone runs no bridge frames and has no player of its own, so it lacks the
    kinds that come from either (_NOT_STANDALONE), and has its goals from a hook of its own
    (features.STANDALONE_HOOKS)."""
    if not isinstance(cover, dict):
        return {}
    hooks = cover.get("hooks")
    if not isinstance(hooks, dict):
        return {k: _NO_COVER for k in (*_HOOK_OF, "event") if not kinds or k in kinds}
    run = [{"mp": _ALONE[0], **{k: v for k, v in cover.items() if v is not None}}]
    out = {kind: _cannot_record({"kind": kind}, run) for kind in _HOOK_OF}
    if cover.get("poll_events") is False:
        out["event"] = _unwatched({"kind": "event"}, run)
    if standalone:
        out |= dict.fromkeys(_NOT_STANDALONE, "a standalone server runs no bridge frames and has "
                             "no player of its own: read a player's log")
        out["goal"] = next((f"a standalone logs goals through the {hook} hook, which is not "
                            f"installed ({hooks.get(hook, 'not known to its bridge')})"
                            for hook in features.STANDALONE_HOOKS
                            if hooks.get(hook) != "installed"), None)
    return {k: why for k, why in out.items() if why and (not kinds or k in kinds)}


@dataclass
class Read:
    """What was read of a session's log, for evaluate(): the records in log order; `losses`, for
    each page that said records were dropped, the highest record number that may be missing;
    whether the engine had stopped, whether it ended cleanly (a stop, or its own exit with code
    0: launcher._ended_cleanly) and whether its end is recorded at all; and, for a running
    session, its heartbeat's (run epoch, mission time) taken before the read (None if unknown)."""
    records: list
    losses: list = field(default_factory=list)
    engine_stopped: bool = False
    clean: bool = False
    end_recorded: bool = False
    live: tuple | None = None


def _bad(i: int, why: str) -> HarnessError:
    """Return the usage error for check i."""
    return HarnessError(EXIT_USAGE, f"check {i}: {why}",
                        'each check: {"name", "expect"|"forbid": {"kind": ...}, "after"?, '
                        '"within"?, "unless_seen"?}; guide checks')


def _fits(kind, value) -> bool:
    """True when `value` is one a field of type `kind` (see S, N, B, T and the tuples) can hold."""
    if isinstance(kind, tuple):
        return isinstance(value, str) and value in kind
    if kind == S:
        return isinstance(value, str)
    if kind == N:
        return (isinstance(value, int | float) and not isinstance(value, bool)
                and math.isfinite(value))
    return value is True or (kind == B and value is False)


def _check_matcher(i: int, key: str, m) -> None:
    """Raise EXIT_USAGE unless `m` is {"kind": <a record kind>, <its field>: <a value that field
    can hold>}."""
    if not isinstance(m, dict) or not isinstance(m.get("kind"), str):
        raise _bad(i, f'"{key}" must be an object with a "kind"')
    fields = RECORD_FIELDS.get(m["kind"])
    if fields is None:
        raise _bad(i, f'"{key}": no record kind {m["kind"]!r} (events lists the kinds)')
    if m["kind"] in _OUTSIDE_RUN:
        raise _bad(i, f'"{key}": {_OUTSIDE_RUN[m["kind"]]}')
    for name, value in m.items():
        if name == "kind":
            continue
        if name not in fields:
            raise _bad(i, f'"{key}": a {m["kind"]} record has no field {name!r} '
                          f"(it has {', '.join(fields) or 'none'})")
        kind = fields[name]
        if kind is X:
            raise _bad(i, f'"{key}": {m["kind"]} field {name!r} is not matchable (not a value)')
        if not _fits(kind, value):
            want = " or ".join(kind) if isinstance(kind, tuple) else kind
            raise _bad(i, f'"{key}": {m["kind"]} field {name!r} holds {want}, not {value!r}')


def validate(checks) -> list:
    """Return `checks` if it is a well-formed check list, else raise EXIT_USAGE naming the first
    bad check. Receives the decoded JSON of a check file."""
    if not isinstance(checks, list) or not checks:
        raise HarnessError(EXIT_USAGE, "a check file is a non-empty JSON list", "guide checks")
    if len(checks) > MAX_CHECKS:
        raise HarnessError(EXIT_USAGE, f"more than {MAX_CHECKS} checks", "split the file")
    for i, c in enumerate(checks):
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not c["name"]:
            raise _bad(i, 'each check is an object with a "name"')
        extra = set(c) - _KEYS
        if extra:
            raise _bad(i, f"unknown key(s) {sorted(extra)}")
        if ("expect" in c) == ("forbid" in c):
            raise _bad(i, 'give exactly one of "expect" and "forbid"')
        for key in _MATCHERS:
            if key in c:
                _check_matcher(i, key, c[key])
        if "within" in c and not (_fits(N, c["within"]) and c["within"] > 0):
            raise _bad(i, '"within" must be a positive number of mission seconds')
    return checks


def _same(a, b) -> bool:
    """Equality that keeps true/false apart from 1/0 (in Python True == 1; QA CR67-11)."""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _matches(rec: dict, m: dict) -> bool:
    """True when record `rec` is of m's kind and has every other field m names, equal."""
    return rec.get("k") == m["kind"] and all(
        f in rec and _same(rec[f], v) for f, v in m.items() if f != "kind")


def _timed(rec: dict) -> bool:
    """True when the record carries a mission time (the bridge writes null only when the
    engine's clock could not be read)."""
    return isinstance(rec.get("t"), int | float)


def _first(recs: list, m: dict | None, lo: int, end: float) -> int | None:
    """Return the index of the first record in recs[lo:] matching `m` and inside the window that
    ends at mission time `end`, or None. A record with no mission time counts only when the
    window has no end (it is in the run, and its time does not matter; QA WP67-5)."""
    if m is None:
        return None
    for i in range(lo, len(recs)):
        r = recs[i]
        inside = r["t"] <= end if _timed(r) else end == math.inf
        if inside and _matches(r, m):
            return i
    return None


def _untimed_match(recs: list, m: dict | None, lo: int) -> bool:
    """True when a record in recs[lo:] matches `m` but has no mission time to place it."""
    return m is not None and any(not _timed(r) and _matches(r, m) for r in recs[lo:])


def _judge(c: dict, recs: list, window: tuple, over: bool, trusted: bool) -> tuple:
    """Return (verdict, why, index of the deciding record or None) for check `c` over the window
    (lo, end): recs[lo:] up to mission time `end`. over: the window has closed; trusted: see the
    module docstring."""
    lo, end = window
    w = _first(recs, c.get("unless_seen"), lo, end)
    if w is not None:
        return "inconclusive", '"unless_seen" happened', w
    want = c.get("expect", c.get("forbid"))
    hit = _first(recs, want, lo, end)
    # issue #83: a waiver the session could not record may have happened unseen, whatever else
    # was seen. What `expect`/`forbid` names, and the window's start, matter only when no hit
    # was seen: a seen record decides, and an `after` nobody saw could only have opened the
    # window sooner (_one has dealt with a window of fixed length and with waivers recorded
    # at or before the seen start; the `after` here was seen, so only a doubt that reaches
    # the whole run counts for it: tail=False). Before "the window is still open": for a kind
    # that cannot be recorded at all, waiting changes nothing, and for one that is only partly
    # unseen this is still the truer reason.
    cannot = _cannot_record(c.get("unless_seen"), recs)
    if not cannot and hit is None:
        cannot = _cannot_record(want, recs) or _cannot_record(c.get("after"), recs, tail=False)
    if cannot:
        return "inconclusive", cannot, hit
    if hit is not None:
        # what a missed record could change: the waiver, or (with a window) where it starts
        if not trusted and ("unless_seen" in c or ("after" in c and "within" in c)):
            return "inconclusive", "seen, but the log may be missing a record that changes " \
                "the window", hit
        return ("passed" if "expect" in c else "failed"), "seen", hit
    return (*_absent(c, recs, lo, over, trusted), None)


def _absent(c: dict, recs: list, lo: int, over: bool, trusted: bool) -> tuple:
    """Return (verdict, why) for check `c` when nothing in its window matched."""
    if not over:
        return "inconclusive", "not seen yet; the window is still open"
    if not trusted:
        return "inconclusive", "not seen, but the engine did not end cleanly (a crash: the " \
            "disk copy may lack its last second)"
    if _untimed_match(recs, c.get("expect", c.get("forbid")), lo) or _untimed_match(
            recs, c.get("unless_seen"), lo):
        return "inconclusive", "a matching record has no mission time to place it"
    return ("failed" if "expect" in c else "passed"), "not seen"


def _one(c: dict, recs: list, last_t: float, over_run: bool, trusted: bool) -> dict:
    """Return {"name", "verdict", "why", "at"} for check `c` over one run's records (recs[0] is
    its "mission" record). last_t: the latest mission time known; over_run: the run is over;
    trusted: see the module docstring."""
    lo, start = 1, recs[0]["t"] if _timed(recs[0]) else 0.0
    if "after" in c:
        a = _first(recs, c["after"], 1, math.inf)
        if a is None:
            # issue #83: with nothing seen, the reason is that nothing could be, where that is so
            return {"name": c["name"], "verdict": "inconclusive", "at": None,
                    "why": _cannot_record(c["after"], recs) or '"after" never happened'}
        # With one seen, an earlier one nobody saw would open the window sooner (tail=False:
        # a missing last look cannot hide an earlier one). That moves the end of a window of
        # fixed length, and it takes in a waiver recorded at or before the seen one, which may
        # be the seen record itself. A waiver or a hit after the seen one is in the window
        # wherever it starts, so with a waiver there the answer is _judge's, the certain one.
        cannot = _cannot_record(c["after"], recs, tail=False)
        w = _first(recs, c.get("unless_seen"), 1, math.inf)
        if cannot and ("within" in c or (w is not None and w <= a and _first(
                recs, c.get("unless_seen"), a + 1, math.inf) is None)):
            return {"name": c["name"], "verdict": "inconclusive", "why": cannot, "at": None}
        if not _timed(recs[a]) and "within" in c:
            return {"name": c["name"], "verdict": "inconclusive",
                    "why": '"after" has no mission time to start the window', "at": None}
        lo, start = a + 1, recs[a]["t"] if _timed(recs[a]) else start
    end = start + c["within"] if "within" in c else math.inf
    verdict, why, i = _judge(c, recs, (lo, end), over_run or last_t > end, trusted)
    return {"name": c["name"], "verdict": verdict, "why": why,
            "at": recs[i].get("t") if i is not None else None}


def _all(checks: list, why: str) -> list:
    """Every check inconclusive for one reason."""
    return [{"name": c["name"], "verdict": "inconclusive", "why": why, "at": None} for c in checks]


def evaluate(checks: list, read: Read) -> dict:
    """Return {"verdict", "first_unmet", "final", "run", "checks", ...} for validated `checks`
    over what was read (see Read)."""
    records = read.records
    starts = [i for i, r in enumerate(records) if r.get("k") == "mission"]
    # final: nothing read can change any more, which is so once the engine's end is recorded
    # (a live session's next records can still change a verdict; QA FRW67-5)
    extra = {"engine_stopped": read.engine_stopped,
             "final": read.engine_stopped and read.end_recorded}
    if not starts:
        why = "no run in the log: none began, or its start was pushed out of the live log"
        return _overall(_all(checks, why), {
            **extra, "run": None, "mission_end_seen": False,
            "crash_suspected": read.engine_stopped and not read.clean})
    recs = records[starts[-1]:]
    i0 = recs[0].get("i", 0)
    # records after the run's start were lost: a later run's start may be among them (WP67-1)
    lost = any(missing > i0 for missing in read.losses)
    ended = any(r.get("k") == "mission_end" for r in recs)
    times = [r["t"] for r in recs if _timed(r)]
    last_t = max(times, default=0.0)
    looks = [r["t"] for r in recs if r.get("k") == "closing_look" and _timed(r)]
    # a closing look counts only when nothing later happened (a stop that did not go through
    # lets the run go on; QA WP67-6). On a build without the end hooks the look is taken while
    # time still runs, so a record flushed after it reads as "later" (QA FRW67-6, accepted:
    # cautious, and only on older builds).
    looked = bool(looks) and looks[-1] >= last_t
    if read.live is not None and read.live[0] == recs[0].get("epoch") \
            and isinstance(read.live[1], int | float):
        # the clock of this run, read before the records: closes windows on a quiet stretch
        # that the kinds read never show (QA WP67-4)
        last_t = max(last_t, read.live[1])
    # the disk copy is complete to the run's end when its mission_end reached it (the end hook
    # writes it), or after a clean stop's closing look; otherwise a crash may have cut it
    # (QA FRW67-4: a limit kill after mission_end is complete; a crash after a look is not)
    short = read.engine_stopped and not ended and not (read.clean and looked)
    run = {"mission": recs[0].get("mission"), "epoch": recs[0].get("epoch"), "i": i0}
    extra = {**extra, "run": run, "mission_end_seen": ended, "crash_suspected": short}
    if lost:
        return _overall(_all(checks, "records after this run's start were lost (a later run may "
                                     "have begun)"), extra)
    results = [_one(c, recs, last_t, ended or read.engine_stopped, not short) for c in checks]
    return _overall(results, extra)


def _overall(results: list, extra: dict) -> dict:
    """Return the run's verdict, the first check with that verdict, the checks and `extra`."""
    verdicts = [r["verdict"] for r in results]
    verdict = ("failed" if "failed" in verdicts
               else "inconclusive" if "inconclusive" in verdicts else "passed")
    first = next((r["name"] for r in results if r["verdict"] == verdict), None)
    return {"verdict": verdict, "first_unmet": None if verdict == "passed" else first,
            "checks": results, **extra}


def _kinds(checks: list) -> list:
    """The record kinds the checks name, plus _RUN_KINDS."""
    named = {c[k]["kind"] for c in checks for k in _MATCHERS if k in c}
    return sorted(named | set(_RUN_KINDS))


def _read_all(sid: str, kinds: list) -> tuple[list, list, bool]:
    """Return (every record of `kinds` that `events` gives for session sid, for each page that
    said records were dropped the highest record number that may be missing, whether any page
    came from the disk copy). Pages through the cursor, at most _MAX_PAGES pages.

    Where the loss is (QA FRW67-2): the live log loses its oldest records, [since, first), so
    the highest missing number is first - 1; the disk copy says it (gap_last)."""
    records, losses, since, from_files = [], [], 0, False
    for _ in range(_MAX_PAGES):
        page = observe.events(sid, since, _PAGE, kinds)
        records += page.get("events", [])
        from_files = from_files or bool(page.get("from_files"))
        if page.get("dropped"):
            missing = (page.get("gap_last") if page.get("from_files")
                       else (page.get("first") or since + 1) - 1)
            losses.append(missing if missing is not None else observe._AFTER_ALL)
        if not page.get("events") or page.get("next") in (None, since):
            return records, losses, from_files
        since = page["next"]
    raise HarnessError(EXIT_FAILED, f"the event log did not end within {_MAX_PAGES} pages",
                       "a bridge bug: report it")


def load(path: str) -> list:
    """Read and validate a check file: a regular file (not a FIFO or device, which would block
    or never end; QA CR67-7), UTF-8 with or without a BOM, at most MAX_FILE_BYTES, plain JSON
    (NaN and Infinity refused; QA CR67-8)."""
    def no_constants(name):
        raise ValueError(f"{name} is not allowed")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise HarnessError(EXIT_USAGE, f"check file {path} is not a regular file",
                                   "give the path of a JSON file")
            data = os.read(fd, MAX_FILE_BYTES + 1)
        finally:
            os.close(fd)
        if len(data) > MAX_FILE_BYTES:
            raise HarnessError(EXIT_USAGE, f"check file {path} is over 1 MiB", "split it")
        return validate(json.loads(data.decode("utf-8-sig"), parse_constant=no_constants))
    except (OSError, ValueError, RecursionError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read check file {path}: {e}",
                           "a JSON list; guide checks") from e


def _live_clock(sess) -> tuple | None:
    """The running session's (run epoch, mission time) from its heartbeat, or None."""
    hb = channel.Channel(sess).heartbeat() or {}
    if hb.get("age_sec", channel.STALE_SEC + 1) > channel.STALE_SEC:
        return None
    return hb.get("run_epoch"), hb.get("mission_time")


def run(sid: str, path: str) -> dict:
    """judge() with the check file at `path`."""
    return judge(sid, load(path))


def judge_or_error(sid: str, checks: list) -> dict:
    """Return judge()'s answer, or {"id", "error", "hint", ...} for a run that cannot be judged;
    for `--checks` on compare and replay (issue #93), whose own work is done by then: its result,
    and the id of a replay that still runs, must not be lost with the verdict. Hence every
    Exception: systemctl can time out (TimeoutExpired), and a build under test writes the log."""
    try:
        return judge(sid, checks)
    except HarnessError as e:
        return {"id": sid, "error": e.message, "hint": e.hint, "code": e.code,
                "details": e.details}
    except Exception as e:
        return {"id": sid, "error": f"{type(e).__name__}: {e}",
                "hint": "run `checks` on this id again; if it fails the same way, read the "
                        "session's `events`: its log may be damaged"}


def judge(sid: str, checks: list) -> dict:
    """Evaluate `checks` (load()'s list) over session sid's event log (live, or the disk copy
    once the engine has stopped); return evaluate()'s answer plus the session id. Whether the
    engine is gone, and its clock, are read BEFORE the log: an engine that ends during the read
    then counts as running, whose verdicts are the cautious ones (QA CR67-5, TA67-5)."""
    sess = session.load(sid)
    if sess.role == "standalone":
        raise HarnessError(EXIT_REFUSED, "a standalone server runs no bridge frames, so its log "
                           "cannot say that an event or a goal did NOT happen",
                           "run checks on a player's session; for damage in a game the "
                           "standalone runs, no session can be checked: read the standalone's "
                           "own log with `events` once it has stopped")
    stopped = not launcher.alive(sess)
    live = None if stopped else _live_clock(sess)
    records, losses, from_files = _read_all(sid, _kinds(checks))
    if from_files and not stopped:
        # the engine ended during the read and events served the lagging disk copy: judge it
        # as stopped, without the clock taken from the live engine (QA FRW67-1)
        stopped, live = True, None
    sess = session.load(sid)           # its end is written when the engine ends
    end_recorded = stopped and sess.ended_by is not None
    read = Read(records, losses, stopped, stopped and launcher._ended_cleanly(sess),
                end_recorded, live)
    return {"id": sid, **evaluate(checks, read)}


def _cfg(p: argparse.ArgumentParser) -> None:
    """Add the `checks` verb's arguments."""
    p.add_argument("id")
    p.add_argument("file", help="check file: a JSON list (guide checks)")


@register("checks", "evaluate a check file over a session's events: passed, failed or "
                    "inconclusive", _cfg)
def _cli_checks(args: argparse.Namespace) -> dict:
    """CLI wrapper for run()."""
    return run(args.id, args.file)
