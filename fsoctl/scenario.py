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

A pilot or advance step must end the way it asked (issue #85): a pilot step by its time running
out, an advance step by its condition when it has one (until_kind) and by its time otherwise,
unless the step names the stop it expects in expect_stop. Any other ending fails the scenario
with exit 9, naming the step and its reply: a manoeuvre cut short by a collision used to be
ignored, and every later step and snapshot then read as if it had happened.
"""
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
        _check_expect_stop(i, kind, value)
    if kind == "keys" and not isinstance(value, list):
        raise _bad(i, "keys takes a list of key names")
    missing = [k for k in _REQUIRED.get(kind, ()) if k not in value]
    if missing:
        raise _bad(i, f"{kind} needs {', '.join(missing)}")


def _check_expect_stop(i: int, kind: str, value: dict) -> None:
    """Raise EXIT_USAGE naming step i if its expect_stop is not one of the bridge's words, or an
    advance step's other fields are not observe.Advance's."""
    want = value.get("expect_stop")
    if want is not None and want not in _STOPS[kind]:
        raise _bad(i, f"{kind} expect_stop must be one of {', '.join(_STOPS[kind])}")
    if kind == "advance":
        try:
            _ = observe.Advance(**_controls(value))
        except TypeError as e:
            raise _bad(i, f"bad advance field: {e}") from None


def _controls(value: dict) -> dict:
    """The step's fields minus expect_stop, which is the scenario's and not the command's."""
    return {k: v for k, v in value.items() if k != "expect_stop"}


def _expected_stop(kind: str, value: dict) -> str:
    """Return the stopped_because a pilot or advance step asks for (see the module docstring)."""
    if value.get("expect_stop") is not None:
        return value["expect_stop"]
    return "condition" if kind == "advance" and value.get("until_kind") else "time"


def _require_stop(i: int, kind: str, value: dict, reply: dict) -> None:
    """Raise EXIT_FAILED naming step i when its reply did not stop the way the step asked."""
    want, got = _expected_stop(kind, value), reply.get("stopped_because")
    if got != want:
        raise HarnessError(EXIT_FAILED, f"scenario step {i} ({kind}) stopped because {got!r}, "
                           f"not {want!r}: the steps after it did not run",
                           f"read details.reply; if that ending is what the step is for, say so "
                           f"with \"expect_stop\": {got!r}", details={"step": i, "reply": reply})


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
    """Run non-snapshot step i; raise EXIT_FAILED if a pilot or advance step ended otherwise
    than it asked."""
    if kind in _STOPS:
        reply = (game.pilot(sid, **_controls(v)) if kind == "pilot"
                 else observe.advance(sid, observe.Advance(**_controls(v))))
        _require_stop(i, kind, v, reply)
    elif kind == "wait_for":
        game.wait_for(sid, v["kind"], v["value"], v.get("timeout", 60.0))
    elif kind == "sexp":
        game.sexp(sid, v["expr"], v.get("mode", "eval"))
    elif kind == "autopilot":
        game.autopilot(sid, v)
    elif kind == "time":
        game.set_time(sid, v.get("compression"), v.get("pause", False), v.get("resume", False))
    elif kind == "keys":
        xinput.keys(sid, v)
    elif kind == "sleep":
        time.sleep(v)


def run(sid: str, steps: list) -> dict:
    """Run validated steps; return {label: {"state", "screenshot"}} for each snapshot."""
    snaps = {}
    for i, step in enumerate(validate(steps)):
        kind, v = next(iter(step.items()))
        if kind == "snapshot":
            # The largest slice the state command gives, in ONE call: compare reads these
            # snapshots and cannot read on from a cut list, and a second call would be a later
            # moment of the mission (issue #33).
            snaps[v] = {"state": game.state(sid, limit=game.LIST_LIMIT_MAX),
                        "screenshot": xinput.screenshot(sid)["path"]}
        else:
            _do(sid, i, kind, v)
    return snaps

