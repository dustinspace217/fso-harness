"""Scenarios: a list of steps run against a session, with named snapshots (used by compare).

Each step is a one-key object:
  {"wait_for": {"kind", "value", "timeout"?}}   game.wait_for
  {"sexp": {"expr", "mode"?}}                     game.sexp
  {"pilot": {pitch, heading, bank, forward, primary, secondary, cm, seconds, expect_stop?}}
  {"advance": {seconds?, until_kind?, until_value?, interrupts?, pause_after?, timeout?,
               expect_stop?}}                     observe.advance (needs an observe bridge)
  {"autopilot": true|false}
  {"time": {"compression"?, "pause"?, "resume"?}}
  {"keys": ["t", "Return", ...]}
  {"sleep": seconds}                              at most 120
  {"snapshot": "label"}                           full game state + screenshot

A step must do what it asked before the next one runs (issue #85): a pilot step must end by its
time running out, an advance step by its condition when it has one (until_kind) and by its time
otherwise, unless the step names the stop it expects in expect_stop (one word: an advance with
interrupts that is meant to end on one says "interrupt"); an autopilot step must be applied; a
time step that pauses or resumes must leave the game that way. Any other outcome raises exit 9
with details {"step", "reply", "outcome": True, "snapshots" (those taken so far)}: a manoeuvre
cut short by a collision used to be ignored, and every later step and snapshot read as if it had
happened. compare records such an outcome as a finding of that run, not as a failure. Any other
error from a step carries details["step"] and "snapshots_taken" (labels) too. An advance step
that ends by time, condition or interrupt leaves the game PAUSED (unless pause_after is false):
a pilot or wait_for mission_time after it needs {"time": {"resume": true}} first.
"""
import json
import math
import time

from . import game, observe, xinput
from .errors import EXIT_FAILED, EXIT_USAGE, HarnessError

_KINDS = ("wait_for", "sexp", "pilot", "advance", "autopilot", "time", "keys", "sleep",
          "snapshot")
# The bridge's stopped_because words (fsoharness.lua flight_stop_reason, advance_stop_reason;
# docs/AGENT-GUIDE.md), so a misspelt expect_stop is refused before the engine starts.
_STOPS = {"pilot": ("time", "collision", "player_dead", "mission_end", "cancelled", "paused",
                    "frame_limit"),
          "advance": ("time", "condition", "interrupt", "mission_end", "player_dead", "popup",
                      "left_gameplay", "could_not_resume", "expired", "cancelled")}
# Words a scenario never receives in a reply: a cancel or an expiry comes from the caller's own
# timeout, which raises instead of replying (C85-8), so expecting one would fail every time.
_UNREACHABLE = ("cancelled", "expired")
MAX_SLEEP = 120.0
MAX_STEPS = 1000
# Keys a step must carry: without them run() would stop mid-scenario with a KeyError, after the
# engine was already launched (cross-family XK-4).
_REQUIRED = {"wait_for": ("kind", "value"), "sexp": ("expr",)}


def _bad(i: int, why: str) -> HarnessError:
    """Return the usage error for scenario step i."""
    return HarnessError(EXIT_USAGE, f"scenario step {i}: {why}", f"step kinds: {', '.join(_KINDS)}")


def _check_step(i: int, step) -> None:
    """Raise EXIT_USAGE naming step i if it is not a well-formed one-key step."""
    if not isinstance(step, dict) or len(step) != 1:
        raise _bad(i, "each step is an object with exactly one key")
    kind, value = next(iter(step.items()))
    if kind not in _KINDS:
        raise _bad(i, f"unknown step {kind!r}")
    if kind == "sleep" and not (isinstance(value, int | float) and 0 <= value <= MAX_SLEEP):
        raise _bad(i, f"sleep must be 0..{MAX_SLEEP:.0f} seconds")
    if kind == "snapshot" and not (isinstance(value, str) and value):
        raise _bad(i, "snapshot needs a non-empty label")
    if kind in ("wait_for", "sexp", "pilot", "advance", "time") and not isinstance(value, dict):
        raise _bad(i, f"{kind} takes an object")
    if kind == "autopilot" and not isinstance(value, bool):
        # bool("false") is True: the string turned autopilot on (issue #85)
        raise _bad(i, f"autopilot takes true or false, not {value!r}")
    if kind in _STOPS:
        _check_stop_step(i, kind, value)
    if kind == "time":
        _check_time_step(i, value)
    if kind == "wait_for":
        # run() hands the timeout to game.wait_for as written: anything but a number failed
        # there with a TypeError, after the engine was launched (review of PR #101)
        t = value.get("timeout", 60.0)
        if isinstance(t, bool) or not isinstance(t, int | float) or math.isnan(t):
            raise _bad(i, f"wait_for timeout must be a number of seconds, not {t!r}")
    if kind == "keys" and not isinstance(value, list):
        raise _bad(i, "keys takes a list of key names")
    missing = [k for k in _REQUIRED.get(kind, ()) if k not in value]
    if missing:
        raise _bad(i, f"{kind} needs {', '.join(missing)}")


def _command_check(i: int, kind: str, check, *args) -> object:
    """Run a command's own session-free check; turn its refusal into step i's EXIT_USAGE."""
    try:
        return check(*args)
    except TypeError as e:
        raise _bad(i, f"bad {kind} field: {e}") from None
    except HarnessError as e:
        raise _bad(i, f"{e.message} ({e.hint})" if e.hint else e.message) from None


def _check_stop_step(i: int, kind: str, value: dict) -> None:
    """Raise EXIT_USAGE naming step i if a pilot or advance step cannot run or cannot be met:
    the command's own checks that need no session (game.check_flight, observe.check_advance),
    and an expect_stop that is not one of the bridge's words or can never come back (G85-9)."""
    want = value.get("expect_stop")
    if want is not None and (want not in _STOPS[kind] or want in _UNREACHABLE):
        meetable = [w for w in _STOPS[kind] if w not in _UNREACHABLE]
        raise _bad(i, f"{kind} expect_stop must be one of {', '.join(meetable)}")
    controls = _controls(value)
    if kind == "pilot":
        flight = _command_check(i, kind, game.check_flight, controls)
        never = want == "collision" and not flight.stop_on_collision
    else:
        _command_check(i, kind, lambda: observe.check_advance(observe.Advance(**controls)))
        never = ((want == "interrupt" and not controls.get("interrupts"))
                 or (want == "condition" and not controls.get("until_kind")))
    if never:
        raise _bad(i, f"expect_stop {want} can never come back from this step (no "
                   f"{'stop_on_collision' if kind == 'pilot' else 'interrupts or until_kind'})")


def _check_time_step(i: int, value: dict) -> None:
    """Raise EXIT_USAGE naming step i for a time step set_time would refuse, or whose pause or
    resume is not a bool ("false" would pause: G85-4)."""
    for name in ("pause", "resume"):
        if not isinstance(value.get(name, False), bool):
            raise _bad(i, f"time {name} must be true or false")
    comp = value.get("compression")
    if comp is not None and (isinstance(comp, bool) or not isinstance(comp, int | float)):
        raise _bad(i, "time compression must be a number")
    _command_check(i, "time", game.check_time_args, comp, value.get("pause", False),
                   value.get("resume", False))


def _controls(value: dict) -> dict:
    """The step's fields minus expect_stop, which is the scenario's and not the command's."""
    return {k: v for k, v in value.items() if k != "expect_stop"}


def _expected_stop(kind: str, value: dict) -> str:
    """Return the stopped_because a pilot or advance step asks for (see the module docstring)."""
    if value.get("expect_stop") is not None:
        return value["expect_stop"]
    return "condition" if kind == "advance" and value.get("until_kind") else "time"


def _outcome_failed(i: int, kind: str, what: str, reply: dict) -> HarnessError:
    """The EXIT_FAILED error for step i, whose reply shows it did not do what it asked."""
    return HarnessError(EXIT_FAILED, f"scenario step {i} ({kind}) {what}: the steps after it "
                        "did not run", "read details.reply",
                        details={"step": i, "reply": reply, "outcome": True})


def _check_outcome(i: int, kind: str, v, reply: dict) -> None:
    """Raise EXIT_FAILED (see _outcome_failed) when step i's reply says it did not do what it
    asked; return quietly otherwise. Steps whose replies say nothing of that pass."""
    if kind in _STOPS:
        want, got = _expected_stop(kind, v), reply.get("stopped_because")
        if got != want:
            err = _outcome_failed(i, kind, f"stopped because {got!r}, not {want!r}", reply)
            if got in _STOPS[kind] and got not in _UNREACHABLE:
                err.hint = (f"read details.reply; if that ending is what the step is for, say "
                            f"so with \"expect_stop\": {json.dumps(got)}")
            raise err
    elif kind == "autopilot" and reply.get("applied") is not True:
        raise _outcome_failed(i, kind, "was not applied", reply)
    elif kind == "time" and (v.get("pause") or v.get("resume")):
        # a resume must reach gameplay: not paused is not enough (a popup, the debrief, G85-5)
        want = "GS_STATE_GAME_PAUSED" if v.get("pause") else "GS_STATE_GAME_PLAY"
        if reply.get("state") != want:
            raise _outcome_failed(i, kind, f"left the game in state {reply.get('state')!r}, "
                                  f"not {want}", reply)


def validate(steps) -> list:
    """Return the steps if every one is well formed; raise EXIT_USAGE naming the first bad one.

    Snapshot labels must be unique: run() keys snapshots by label, so a repeated label would
    silently replace the earlier snapshot and compare would diff fewer than were declared.
    """
    if not isinstance(steps, list):
        raise HarnessError(EXIT_USAGE, "a scenario is a list of steps", "e.g. [{\"sleep\": 1}]")
    if len(steps) > MAX_STEPS:
        raise HarnessError(EXIT_USAGE, f"more than {MAX_STEPS} steps", "split the scenario")
    labels: set[str] = set()
    for i, step in enumerate(steps):
        _check_step(i, step)
        label = step.get("snapshot")
        if label is not None:
            if label in labels:
                raise _bad(i, f"snapshot label {label!r} is used twice")
            labels.add(label)
    return steps


def _do(sid: str, i: int, kind: str, v) -> None:
    """Run non-snapshot step i; raise EXIT_FAILED if its reply shows it did not do what it
    asked (_check_outcome)."""
    reply = None
    if kind == "pilot":
        reply = game.pilot(sid, **_controls(v))
    elif kind == "advance":
        reply = observe.advance(sid, observe.Advance(**_controls(v)))
    elif kind == "wait_for":
        game.wait_for(sid, v["kind"], v["value"], v.get("timeout", 60.0))
    elif kind == "sexp":
        game.sexp(sid, v["expr"], v.get("mode", "eval"))
    elif kind == "autopilot":
        reply = game.autopilot(sid, v)
    elif kind == "time":
        reply = game.set_time(sid, v.get("compression"), v.get("pause", False),
                              v.get("resume", False))
    elif kind == "keys":
        xinput.keys(sid, v)
    elif kind == "sleep":
        time.sleep(v)
    if kind in ("pilot", "advance", "autopilot", "time"):
        # by kind, not by "a reply came back": a null or non-object reply is not a pass (W85-1)
        if not isinstance(reply, dict):
            raise _outcome_failed(i, kind, f"gave an unreadable reply ({type(reply).__name__})",
                                  {"reply": reply})
        _check_outcome(i, kind, v, reply)


def run(sid: str, steps: list) -> dict:
    """Run validated steps; return {label: {"state", "screenshot"}} for each snapshot."""
    snaps = {}
    for i, step in enumerate(validate(steps)):
        kind, v = next(iter(step.items()))
        try:
            if kind == "snapshot":
                # The largest slice the state command gives, in ONE call: compare reads these
                # snapshots and cannot read on from a cut list, and a second call would be a
                # later moment of the mission (issue #33).
                snaps[v] = {"state": game.state(sid, limit=game.LIST_LIMIT_MAX),
                            "screenshot": xinput.screenshot(sid)["path"]}
            else:
                _do(sid, i, kind, v)
        except HarnessError as e:
            # every step's error says which step it was (C85-4); an outcome keeps the snapshots
            # taken so far for compare, any other error only their labels: an error's details
            # reach the CLI and MCP output, and full states there are mostly tokens (G85-2)
            e.details.setdefault("step", i)
            if e.details.get("outcome"):
                e.details["snapshots"] = snaps
            else:
                e.details["snapshots_taken"] = list(snaps)
            raise
    return snaps

