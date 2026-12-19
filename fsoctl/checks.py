"""Check verdicts (issue #67): a list of expectations evaluated over a session's event log, with one
verdict for the run: passed, failed or inconclusive.

WHY: without this an agent holds every expectation in its own context, polls `events`, and judges
the run itself, on every run and every replay (token cost). And a check that did not pass is not
always a failure: when the thing that should have set it off never happened, the run says
nothing either way. "inconclusive" names that case.

A check file is a JSON list (at most MAX_CHECKS) of objects:
  {"name": "...",                        what the reply calls it
   "expect" | "forbid": MATCHER,         exactly one of the two
   "after": MATCHER,                     optional: the window starts at its first match
   "within": seconds,                    optional: the window's length in mission seconds
   "unless_seen": MATCHER}               optional: a match in the window waives the check
A MATCHER is {"kind": <record kind>, <field>: <value>, ...}: a record of that kind whose fields
equal every value given (goal/event "name" and "status", death/arrive/depart "ship", message
"name", state "to"; see `events`). Only the current run's records count: those from the last
"mission" record on (a restart starts a new run).

Evaluated per check (window = from the `after` match, or the run's start, to `within` later):
  after given and never seen            inconclusive
  unless_seen seen in the window        inconclusive (waived)
  expect: a match in the window         passed
          none, the window is over      failed   (over: the run passed its end, or ended)
          none, the window is not over  inconclusive
  forbid: a match in the window         failed
          none, the window is over      passed
          none, the window is not over  inconclusive
A verdict that rests on a record NOT being seen (expect failed, forbid passed) is inconclusive
when the log dropped records: the missing one may be among them (QA, design audit). The run's
verdict is failed if any check failed, else inconclusive if any was, else passed. A failed check
is a finding, not a failure of the command: exit 0 (project rule).
"""
import argparse
import json
from pathlib import Path

from . import launcher, observe, session
from .cli import register
from .errors import EXIT_USAGE, HarnessError

MAX_CHECKS = 200
MAX_FILE_BYTES = 1024 * 1024
_PAGE = 1000                    # = the bridge's H.EVENTS_READ_MAX
# The live log keeps 20,000 records; the disk copy at most its file cap. 200 pages of 1000 is
# more than either, so a read that needs more pages is a broken cursor, not a long run.
_MAX_PAGES = 200
_KEYS = {"name", "expect", "forbid", "after", "within", "unless_seen"}
_MATCHERS = ("expect", "forbid", "after", "unless_seen")


def _bad(i: int, why: str) -> HarnessError:
    """Return the usage error for check i."""
    return HarnessError(EXIT_USAGE, f"check {i}: {why}",
                        'each check: {"name", "expect"|"forbid": {"kind": ...}, "after"?, '
                        '"within"?, "unless_seen"?}; guide checks')


def _check_matcher(i: int, key: str, m) -> None:
    """Raise EXIT_USAGE unless `m` is {"kind": str, field: scalar, ...}. A typo must never read
    as "never matched", so the shape is checked strictly."""
    if not isinstance(m, dict) or not isinstance(m.get("kind"), str) or not m["kind"]:
        raise _bad(i, f'"{key}" must be an object with a "kind"')
    for field, value in m.items():
        plain = value is None or isinstance(value, str | int | float | bool)
        if not isinstance(field, str) or not plain:
            raise _bad(i, f'"{key}" field {field!r} must name a plain value')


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
        w = c.get("within")
        if w is not None and (isinstance(w, bool) or not isinstance(w, int | float) or w <= 0):
            raise _bad(i, '"within" must be a positive number of mission seconds')
    return checks


def _matches(rec: dict, m: dict) -> bool:
    """True when record `rec` is of m's kind and has every other field m names, equal."""
    return rec.get("k") == m["kind"] and all(rec.get(f) == v for f, v in m.items() if f != "kind")


def _first(recs: list, m: dict | None, start: float, end: float) -> dict | None:
    """Return the first record matching `m` with start <= t <= end, or None."""
    if m is None:
        return None
    for r in recs:
        t = r.get("t")
        if isinstance(t, int | float) and start <= t <= end and _matches(r, m):
            return r
    return None


def _one(c: dict, recs: list, last_t: float, ended: bool, dropped: bool) -> dict:
    """Return {"name", "verdict", "why", "at"} for check `c` over the current run's records.
    last_t: the latest mission time seen; ended: the run is over (mission_end, or the engine
    stopped); dropped: the log is missing records."""
    out = {"name": c["name"], "at": None}
    start = 0.0
    if "after" in c:
        hit = _first(recs, c["after"], 0.0, float("inf"))
        if hit is None:
            return {**out, "verdict": "inconclusive", "why": '"after" never happened'}
        start = hit["t"]
    end = start + c["within"] if "within" in c else float("inf")
    over = ended or last_t > end
    waived = _first(recs, c.get("unless_seen"), start, end)
    if waived is not None:
        return {**out, "verdict": "inconclusive", "why": '"unless_seen" happened',
                "at": waived["t"]}
    want = c.get("expect", c.get("forbid"))
    hit = _first(recs, want, start, end)
    if hit is not None:
        verdict = "passed" if "expect" in c else "failed"
        return {**out, "verdict": verdict, "why": "seen", "at": hit["t"]}
    if not over:
        return {**out, "verdict": "inconclusive", "why": "not seen yet; the window is still open"}
    if dropped:
        return {**out, "verdict": "inconclusive",
                "why": "not seen, but the log dropped records (it may be among them)"}
    return {**out, "verdict": "failed" if "expect" in c else "passed", "why": "not seen"}


def evaluate(checks: list, records: list, ended: bool, dropped: bool) -> dict:
    """Return {"verdict", "first_unmet", "checks"} for validated `checks` over `records` (a
    session's event records in order). Only the current run counts: from the last "mission"
    record on. `ended`: the engine stopped (a "mission_end" record in the run also counts)."""
    last_run = max((i for i, r in enumerate(records) if r.get("k") == "mission"), default=0)
    recs = records[last_run:]
    ended = ended or any(r.get("k") == "mission_end" for r in recs)
    times = [r["t"] for r in recs if isinstance(r.get("t"), int | float)]
    last_t = max(times, default=0.0)
    results = [_one(c, recs, last_t, ended, dropped) for c in checks]
    verdicts = {r["verdict"] for r in results}
    verdict = ("failed" if "failed" in verdicts
               else "inconclusive" if "inconclusive" in verdicts else "passed")
    unmet = next((r["name"] for r in results if r["verdict"] != "passed"), None)
    return {"verdict": verdict, "first_unmet": unmet, "checks": results,
            "run_end_seen": ended, "dropped": dropped}


def _read_all(sid: str) -> tuple[list, bool]:
    """Return (every record `events` gives for session sid, whether any page said records were
    dropped). Pages through the cursor, at most _MAX_PAGES pages."""
    records, dropped, since = [], False, 0
    for _ in range(_MAX_PAGES):
        page = observe.events(sid, since, _PAGE)
        records += page.get("events", [])
        dropped = dropped or bool(page.get("dropped"))
        if not page.get("events") or page.get("next") in (None, since):
            return records, dropped
        since = page["next"]
    raise HarnessError(EXIT_USAGE, f"the event log did not end within {_MAX_PAGES} pages",
                       "a bridge bug: report it")


def load(path: str) -> list:
    """Read and validate a check file (UTF-8 JSON, at most MAX_FILE_BYTES)."""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise HarnessError(EXIT_USAGE, f"check file {path} is over 1 MiB", "split it")
        return validate(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read check file {path}: {e}",
                           "a JSON list; guide checks") from e


def run(sid: str, path: str) -> dict:
    """Evaluate the check file at `path` over session sid's event log (live, or the disk copy
    once the engine has stopped); return evaluate()'s answer plus the session id."""
    checks = load(path)
    sess = session.load(sid)
    records, dropped = _read_all(sid)
    ended = not launcher.alive(sess)
    return {"id": sid, **evaluate(checks, records, ended, dropped)}


def _cfg(p: argparse.ArgumentParser) -> None:
    """Add the `checks` verb's arguments."""
    p.add_argument("id")
    p.add_argument("file", help="check file: a JSON list (guide checks)")


@register("checks", "evaluate a check file over a session's events: passed, failed or "
                    "inconclusive", _cfg)
def _cli_checks(args: argparse.Namespace) -> dict:
    """CLI wrapper for run()."""
    return run(args.id, args.file)
