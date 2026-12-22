"""compare / renderer_compare: run one scenario twice and diff the snapshots.

compare runs two engine builds (e.g. master vs a branch); renderer_compare runs one build on OpenGL
then Vulkan. The runs happen one after the other, never at the same time, so both see the same
machine load. Each snapshot is diffed two ways: game state (ships, goals, events; positions and
hull with tolerances) and the screenshots (ImageMagick's mean absolute error, 0..1).

Honest limit: the engine has no fixed timestep, so two runs of the SAME build drift a little; use
the tolerances, and treat goal/event/ship-list differences as the strong signal.
"""
import argparse
import json
import math
import os
import re
import secrets
import subprocess
import string
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import checks, game, launcher, observe, platform, scenario, session
from .cli import as_harness_error, register
from .errors import EXIT_ENGINE, EXIT_LAUNCH, EXIT_REFUSED, EXIT_USAGE, HarnessError
from .launcher import LaunchRequest
from .platform import programs

_MAE = re.compile(r"\(([0-9.eE+-]+)\)")   # "123.4 (0.00188)": the normalised value
_MAGICK_TIMEOUT = 60
# What a run can fail with besides HarnessError: systemctl timing out on a busy machine, a file
# that is gone. Turned into one inside a comparison, so the error keeps the runs' ids (issue #93).
_TOOL_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
# The state reply's lists and the word for one entry. The bridge sets <list>_truncated when a
# list was cut at the limit (ships: QA SF-15; goals and events: issue #33). A truncated list
# cannot prove two runs had the same ships, goals or events, so it blocks an "identical" verdict.
_LISTS = (("ships", "ship"), ("goals", "goal"), ("events", "event"))
# Stage switches every comparison run uses, so both runs start the mission the same way.
_RUN_DEFAULTS = {"pilot_mode": "create", "skip_movies": True, "dismiss_popups": True,
                 "skip_command_briefing": True, "skip_briefing": True}


def _by_name(items: list[dict]) -> dict[str, dict]:
    """Index a list of {"name": ...} records by name (ships: FSO keeps ship names unique)."""
    return {x["name"]: x for x in items}


# The engine's event lookup ignores ASCII case only (stricmp is strcasecmp, which compares
# bytes); str.lower would also fold letters like "Ä" the engine keeps apart (F84-6).
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# Entry kinds that say a part of the state could not be compared, not that the runs differ:
# the verdict names them on a line of their own (F84-4).
_NOT_COMPARED = ("event_name_shared", "status_unknown", "unread")
_UNREAD_NAMED = 10       # names listed in the verdict's "not compared" line; the rest counted


def _event_key(name: str) -> str:
    """Fold an event name as the engine's lookup does (ASCII case only)."""
    return name.translate(_ASCII_LOWER)


def _goal_key(name: str) -> str:
    """Goals are read by index, never looked up by name: no folding."""
    return name


def _by_occurrence(items: list[dict], fold: Callable[[str], str]) -> dict[tuple[str, int], dict]:
    """Index goals or events by (fold(name), how many earlier entries share it), in list order:
    the bridge lists a mission's goals and events in mission-file order, so the k-th entry of a
    shared name is the same entry in both runs. Indexed by name alone, all but the last of a
    shared name were never compared (issue #84). `fold` is _goal_key or _event_key (the
    engine's event lookup ignores case). Occurrences count within the list
    passed in, so both lists must start at the same offset (compare reads from 0)."""
    seen: dict[str, int] = {}
    out = {}
    for x in items:
        key = fold(x["name"])
        n = seen.get(key, 0)
        seen[key] = n + 1
        out[(key, n)] = x
    return out


def _entry(kind_fields: dict, name: str, n: int, shared: bool) -> dict:
    """A diff entry naming a goal or event; `occurrence` (0-based) only for a shared name."""
    out = {**kind_fields, "name": name}
    if shared:
        out["occurrence"] = n
    return out


def _ship_diffs(name: str, a: dict, b: dict, pos_tol: float, hull_tol: float) -> list[dict]:
    """Return position/hull differences for one ship present in both snapshots.

    A field the bridge could not read is null (QA SF-15): null against a number is a difference;
    null against null is an "unread" entry ({"kind": "unread", "of": "position"|"hull", "name"}):
    nothing can be said either way, so the runs are not "identical" (issue #105).
    """
    out = [{"kind": "unread", "of": of, "name": name}
           for of, key in (("position", "pos"), ("hull", "hull_pct"))
           if a.get(key) is None and b.get(key) is None]
    pa, pb = a.get("pos"), b.get("pos")
    if (pa is None) != (pb is None):
        out.append({"kind": "position", "name": name, "a": pa, "b": pb})
    elif pa is not None:
        delta = math.dist(pa, pb)
        if delta > pos_tol:
            out.append({"kind": "position", "name": name, "delta": round(delta, 3)})
    ha, hb = a.get("hull_pct"), b.get("hull_pct")
    if (ha is None) != (hb is None):
        out.append({"kind": "hull", "name": name, "a": ha, "b": hb})
    elif ha is not None and abs(ha - hb) > hull_tol:
        out.append({"kind": "hull", "name": name, "delta": round(abs(ha - hb), 3)})
    return out


def _status_diff(kind: str, k: tuple[str, int], ea: dict, eb: dict, shared: bool) -> list[dict]:
    """Return the status entries for one goal or event present in both runs: none when they
    agree; status_unknown when NEITHER run could read it (the bridge says "unknown" for an event
    whose name cannot go into a sexp, a parenthesis in it say, and for a goal value it does not
    know: two unknowns are not an agreement, F84-1); else the status change, one read and one
    unknown included (that is a difference between the runs, G84-2)."""
    out = []
    if ea["status"] == eb["status"] == "unknown":
        out.append(_entry({"kind": "status_unknown", "of": kind}, ea["name"], k[1], shared))
    elif ea["status"] != eb["status"]:
        out.append(_entry({"kind": kind, "a": ea["status"], "b": eb["status"]},
                          ea["name"], k[1], shared))
    return out


def _count_of(items: dict[tuple[str, int], dict], folded: str) -> int:
    """How many entries of one run carry the folded name."""
    return sum(1 for name, _ in items if name == folded)


def _list_diffs(items_a: list[dict], items_b: list[dict], kind: str) -> list[dict]:
    """Return diff_states' entries for one list (kind "goal" or "event"); see its docstring."""
    diffs: list[dict] = []
    fold = _event_key if kind == "event" else _goal_key
    ga = _by_occurrence(items_a, fold)
    gb = _by_occurrence(items_b, fold)
    both = {**gb, **ga}
    shared = {name for name, n in both if n > 0}
    for k in sorted(ga.keys() - gb.keys()):
        diffs.append(_entry({"kind": "only_in_a", "of": kind}, ga[k]["name"], k[1],
                            k[0] in shared))
    for k in sorted(gb.keys() - ga.keys()):
        diffs.append(_entry({"kind": "only_in_b", "of": kind}, gb[k]["name"], k[1],
                            k[0] in shared))
    for k in sorted(ga.keys() & gb.keys()):
        if ga[k]["name"] != gb[k]["name"]:
            # only events can differ here (their keys ignore case): the engine sees one event,
            # but a build that parses names differently is worth seeing (F84-5, G84-6)
            diffs.append({"kind": "renamed", "of": kind, "a": ga[k]["name"], "b": gb[k]["name"]})
        # a later event of a shared name carries the first one's status (diff_states' docstring)
        if kind == "event" and k[1] > 0:
            continue
        diffs += _status_diff(kind, k, ga[k], gb[k], k[0] in shared)
    if kind == "event":
        for name in sorted(shared):
            diffs.append({"kind": "event_name_shared", "name": both[(name, 0)]["name"],
                          "count": {"a": _count_of(ga, name), "b": _count_of(gb, name)}})
    return diffs


def diff_states(a: dict, b: dict, pos_tol: float = 1.0, hull_tol: float = 1.0) -> list[dict]:
    """Return the differences between two state snapshots that exceed the tolerances.

    Entry shapes: {"kind": "state" | "mission", "a", "b"}; ship entries ("missing_in_a",
    "missing_in_b", "position", "hull"); {"kind": "goal" | "event", "name", "a", "b"} for a
    status change; {"kind": "only_in_a" | "only_in_b", "of": "goal" | "event", "name"} for an
    entry present in one run only (a goal that exists in one build only is exactly the kind of
    change a comparison is for). Where a name is shared, goal and event entries also carry
    "occurrence": 0-based, in list order (issue #84). {"kind": "renamed", "of": "event", "a",
    "b"} is an event whose name changed only in case: a difference. Three entries say instead that
    part of the state could NOT be compared (_NOT_COMPARED), so such a comparison is never
    "identical" either: {"kind": "event_name_shared", "name", "count": {"a", "b"}} once per
    event name that more than one event carries (ASCII case ignored), because the bridge reads
    an event's status by name and the engine answers for the first, so the later ones' statuses
    are copies; {"kind": "status_unknown", "of", "name"} where neither run could read it; and
    {"kind": "unread", "of": "position" | "hull", "name"} for a ship neither run could read.
    """
    diffs: list[dict] = []
    if a.get("state") != b.get("state"):
        diffs.append({"kind": "state", "a": a.get("state"), "b": b.get("state")})
    # snapshots of different missions are never alike, whatever their lists hold (#84); near
    # a run's end this also catches one run read before and one after its end hook
    if a.get("mission") != b.get("mission"):
        diffs.append({"kind": "mission", "a": a.get("mission"), "b": b.get("mission")})
    sa, sb = _by_name(a.get("ships", [])), _by_name(b.get("ships", []))
    for name in sorted(sa.keys() - sb.keys()):
        diffs.append({"kind": "missing_in_b", "name": name})
    for name in sorted(sb.keys() - sa.keys()):
        diffs.append({"kind": "missing_in_a", "name": name})
    for name in sorted(sa.keys() & sb.keys()):
        diffs += _ship_diffs(name, sa[name], sb[name], pos_tol, hull_tol)
    for key, kind in _LISTS[1:]:
        diffs += _list_diffs(a.get(key, []), b.get(key, []), kind)
    return diffs


def parse_mae(text: str) -> float:
    """Return the normalised (0..1) mean absolute error from `magick compare -metric MAE`."""
    m = _MAE.search(text)
    if not m:
        raise HarnessError(EXIT_LAUNCH, f"could not read the image difference: {text[:120]!r}",
                           "is ImageMagick installed?")
    return float(m.group(1))


def _need_magick() -> None:
    """Refuse (EXIT_LAUNCH) when ImageMagick's `magick` is not on PATH.

    Called before any session starts. WHY first: the picture comparison is the last step, so
    without this check two whole sessions ran and then the verb died of a bare
    FileNotFoundError (seen on Windows, where ImageMagick is not part of the system).
    """
    _magick()


def _magick() -> str:
    """Return the ImageMagick program to run, or refuse (EXIT_LAUNCH) when it is not on
    PATH. On Windows the full path it was found at, so that starting it looks nowhere else
    (platform/programs.py); elsewhere the plain name."""
    found = programs.find("magick")
    if found is None:
        raise HarnessError(EXIT_LAUNCH, "ImageMagick is not installed; the comparison "
                           "needs it to tell two screenshots apart",
                           "install ImageMagick so that the `magick` command is on PATH")
    return found if platform.NAME == "windows" else "magick"


def _png_size(path: str) -> tuple[int, int] | None:
    """Return a PNG's (width, height) from its header, None for a file that is no PNG. A file that
    cannot be opened raises: an unknown size must not pass for the same size."""
    with open(path, "rb") as f:
        head = f.read(24)              # signature (8), chunk length and "IHDR" (8), width, height
    if len(head) < 24 or not head.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def diff_images(a_path: str, b_path: str, out_path: str) -> dict:
    """Compare two screenshots; return {"mean_abs_diff" (0..1), "diff_image"}, or both None and
    "sizes" when the pictures are not the same size. WHY looked at first: ImageMagick 7 compares
    only the part both have (7.1.2: 0 for a picture and its left half, the right one white)."""
    sizes = [_png_size(a_path), _png_size(b_path)]
    if None not in sizes and sizes[0] != sizes[1]:
        return {"mean_abs_diff": None, "diff_image": None, "sizes": sizes}
    try:
        r = subprocess.run([_magick(), "compare", "-metric", "MAE", a_path, b_path, out_path],
                           capture_output=True, text=True, timeout=_MAGICK_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise HarnessError(EXIT_ENGINE, f"magick compare gave no answer in {_MAGICK_TIMEOUT} s",
                           f"the screenshots are {a_path} and {b_path}") from None
    if r.returncode not in (0, 1):   # 0 = same, 1 = different, 2 = error
        raise HarnessError(EXIT_LAUNCH, f"magick compare failed: {r.stderr.strip()[:200]}",
                           f"the screenshots are {a_path} and {b_path}")
    return {"mean_abs_diff": parse_mae(r.stderr), "diff_image": out_path}


def _run_once(binary: str, launch: dict, steps: list, renderer: str) -> dict:
    """Launch, run the scenario, stop; return {"id", "renderer", "display_server",
    "repeatability", "warnings" (the launch's own), "snapshots", "step_outcome"}. step_outcome
    is None, or {"step", "message", "reply"} for a step that did not do what it asked
    (scenario's outcome check): in a comparison that is a finding about this run, so it is kept
    with the snapshots taken before it and the other run still goes ahead (issue #85; the
    project's rule: a finding is not a failure). Any other error ends the comparison."""
    # Linux: both runs on Xvfb unless the caller says otherwise, so a difference is the builds'
    # or renderers', not GPU against software; "auto" could pick Weston for one run and Xvfb for
    # the next (QA CR-1). Elsewhere there is no display to choose (XFA-1/XFK-1).
    pinned = {"display": "xvfb"} if platform.NAME == "linux" else {}
    fields = {**_RUN_DEFAULTS, **pinned, **launch, "binary": binary, "renderer": renderer}
    try:
        req = LaunchRequest(**fields)
    except TypeError as e:
        raise HarnessError(EXIT_USAGE, f"bad launch field: {e}", "use LaunchRequest fields") from e
    r = launcher.launch(req)
    outcome = None
    try:
        try:
            snaps = scenario.run(r["id"], steps)
        except HarnessError as e:
            if not e.details.get("outcome"):
                raise
            snaps = e.details["snapshots"]
            outcome = {"step": e.details["step"], "message": e.message,
                       "reply": e.details.get("reply")}
        finally:
            launcher.stop(r["id"])
    except HarnessError as e:         # the stop's own failure included
        e.with_launch(r)
        if outcome:                   # the finding outlives a failed stop (W85-4)
            e.details["step_outcome"] = outcome
        raise
    except _TOOL_ERRORS as e:
        raise as_harness_error(e).with_launch(r) from e
    return {"id": r["id"], "renderer": r["renderer"], "display_server": r.get("display_server"),
            "repeatability": r.get("repeatability"), "warnings": r.get("warnings") or [],
            "snapshots": snaps, "step_outcome": outcome}


def shared_seed(launch: dict) -> dict:
    """Return the launch fields with one seed for both runs.

    WHY: two runs left to pick their own random seeds differ for that reason alone, which a
    comparison would report as the builds' (or renderers') difference. A caller's own "seed"
    (0 included: no seed for either run) is kept; a missing or null one is replaced.
    """
    if launch.get("seed") is not None:     # an explicit null still gets one shared seed (CR-25)
        return launch
    return {**launch, "seed": secrets.randbelow(launcher.SEED_MAX) + 1}


# metres of position, hull percentage points, image mean absolute error (0..1)
_DEFAULT_TOL = {"pos": 1.0, "hull": 1.0, "image": 0.01}


def _truncated(a: dict, b: dict, key: str) -> bool | None:
    """True if either snapshot's list was cut, False if both say complete, None if either lacks
    the flag `key` (a state taken outside a mission has empty lists and no flags; one from an
    older bridge has no flags either): unknown, which never counts as complete."""
    flags = [a.get(key), b.get(key)]
    if True in flags:
        return True
    return None if None in flags else False


def _diff_runs(a: dict, b: dict, tol: dict) -> dict:
    """Diff every snapshot label both runs produced; tol = {"pos": m, "hull": pct, ...}."""
    out = {}
    for label in sorted(a["snapshots"].keys() & b["snapshots"].keys()):
        sa, sb = a["snapshots"][label], b["snapshots"][label]
        diff_png = str(Path(session.run_dir(session.load(b["id"]))) / f"diff-{label}.png")
        out[label] = {"state_diffs": diff_states(sa["state"], sb["state"], tol["pos"],
                                                 tol["hull"]),
                      **{f"{name}_truncated": _truncated(sa["state"], sb["state"],
                                                         f"{name}_truncated")
                         for name, _ in _LISTS},
                      "image": diff_images(sa["screenshot"], sb["screenshot"], diff_png)}
    return out


def _stop_of(outcome: dict) -> object:
    """How a step outcome ended (the reply's stopped_because, or the whole reply)."""
    reply = outcome.get("reply")
    return reply.get("stopped_because", reply) if isinstance(reply, dict) else reply


def _verdict(a: dict, b: dict, snaps: dict, tol: dict) -> dict:
    """Decide whether two runs match, and say why not.

    WHY every condition: each one is a way the old all()-over-shared-snapshots check returned
    "identical" without comparing anything (QA SF-12, TA-9): no snapshots at all, a label only
    one run took, a ship, goal or event list cut at the bridge's cap, and screenshots that were
    never judged.
    states_identical keeps the state-only answer for callers who expect render differences.
    """
    only_a = sorted(a["snapshots"].keys() - b["snapshots"].keys())
    only_b = sorted(b["snapshots"].keys() - a["snapshots"].keys())
    why: list[str] = []
    if a.get("display_server") != b.get("display_server"):
        # GPU (Weston) and software (Xvfb) pixels differ for the same build (QA CR-1).
        why.append(f"the runs used different displays (a: {a.get('display_server')}, b: "
                   f"{b.get('display_server')}); give both the same --display")
    oa, ob = a.get("step_outcome"), b.get("step_outcome")
    if oa and ob and oa["step"] == ob["step"] and _stop_of(oa) == _stop_of(ob):
        # the same ending in both runs is one line, not two; it still keeps the verdict off
        # "identical", since the steps after it were not compared (W85-5)
        why.append(f"both runs: {oa['message']} (step_outcomes)")
    else:
        why += [f"run {name}: {o['message']} (step_outcomes)"
                for name, o in (("a", oa), ("b", ob)) if o]
    if not snaps:
        why.append("no snapshot was taken by both runs; " + (
            "a step ended the run before its snapshots (step_outcomes)" if oa or ob
            else "add a snapshot step"))
    if only_a or only_b:
        why.append(f"snapshot labels differ (only in a: {only_a}, only in b: {only_b})")
    for label, s in snaps.items():
        differ = [d for d in s["state_diffs"] if d["kind"] not in _NOT_COMPARED]
        if differ:
            why.append(f"{label}: {len(differ)} state difference(s)")
        unread = sorted({d["name"] for d in s["state_diffs"] if d["kind"] in _NOT_COMPARED})
        if unread:
            # not a difference between the runs: parts neither run could read (F84-4); named up
            # to a cap, so a mission with hundreds of unreadable names gives one short line
            more = f" and {len(unread) - _UNREAD_NAMED} more" if len(unread) > _UNREAD_NAMED else ""
            why.append(f"{label}: not compared, {', '.join(unread[:_UNREAD_NAMED])}{more}: the "
                       f"later events of a shared name (the engine reads the first one's "
                       f"status only), or a value neither run could read")
        for name, one in _LISTS:
            if s[f"{name}_truncated"] is True:
                # compare's own sessions have ended by now, so the advice is to launch again
                why.append(f"{label}: {one} list truncated by the bridge, {name} not fully "
                           f"compared (compare reads at most {game.LIST_LIMIT_MAX} entries of "
                           f"a list; to see the rest, launch each build and read on with "
                           f"`state --offset {game.LIST_LIMIT_MAX}`)")
        unknown = [one for name, one in _LISTS if s[f"{name}_truncated"] is None]
        if unknown:
            # ONE line for all of them: a snapshot taken outside a mission lacks all three
            # flags, and "update the bridge" three times over was wrong advice for it.
            lists = "list is" if len(unknown) == 1 else "lists are"
            why.append(f"{label}: unknown whether the {', '.join(unknown)} {lists} complete "
                       f"(the state has no *_truncated flag for them: it was taken outside a "
                       f"mission, or by an older bridge)")
        why += _picture_reasons(label, s["image"], tol["image"])
    states_same = bool(snaps) and not (only_a or only_b) and all(
        not s["state_diffs"] and all(s[f"{name}_truncated"] is False for name, _ in _LISTS)
        for s in snaps.values())
    return {"identical_within_tolerance": not why, "states_identical": states_same,
            "not_identical_because": why, "only_in_a": only_a, "only_in_b": only_b}


def _picture_reasons(label: str, image: dict, tol: float = math.inf) -> list[str]:
    """Return why a snapshot's two pictures are not the same within `tol`: one sentence or none.
    With no `tol` only a difference in size is said."""
    if image["mean_abs_diff"] is None:
        a, b = ("x".join(map(str, size)) for size in image["sizes"])
        return [f"{label}: the screenshots differ in size ({a} and {b}), so they were not compared"]
    if image["mean_abs_diff"] > tol:
        return [f"{label}: image differs by {image['mean_abs_diff']:.4f} (tolerance {tol})"]
    return []


def _repeat_pair(a: dict, b: dict) -> dict:
    """Return {"repeatability": {"a", "b"}} plus a warning when the two runs repeat differently
    (an unscanned AppImage beside an unpacked build: different Lua seeding and event coverage),
    so a difference that comes from that is not read as the builds' (QA FR8-2)."""
    ra, rb = a.get("repeatability"), b.get("repeatability")
    out: dict[str, Any] = {"repeatability": {"a": ra, "b": rb}}
    if not (isinstance(ra, dict) and isinstance(rb, dict)):
        return out
    # only differences that change what a run can show: the level, or one build unscanned
    # (hooks off); notes that differ in a flag neither launch used are not worth a warning
    # (QA FR9-5)
    def unscanned(r: dict) -> bool:
        return any("could not be scanned" in n for n in r.get("notes") or [])
    if ra.get("level") != rb.get("level"):
        out["repeatability_warning"] = (f"the runs repeat differently ({ra.get('level')} / "
                                        f"{rb.get('level')}); see each run's notes")
    elif unscanned(ra) != unscanned(rb):
        out["repeatability_warning"] = ("one build could not be scanned, so its engine hooks were "
                                        "off: its events and Lua seeding differ from the other's")
    elif (isinstance(ra.get("hooks_off"), list) and isinstance(rb.get("hooks_off"), list)
          and set(ra["hooks_off"]) != set(rb["hooks_off"])):
        only = sorted(set(ra["hooks_off"]) ^ set(rb["hooks_off"]))
        out["repeatability_warning"] = ("the runs were not handed the same engine hooks ("
                                        + ", ".join(only) + " in one run only), so their event "
                                        "records differ in kind: a build that lacks the hook, "
                                        "or only a scan that missed it in one run (each run's "
                                        "hooks_off, and its launch warnings, say which)")
    return out


def _launch_warnings(runs: dict[str, dict]) -> list[str]:
    """Return the launches' warnings, each with its run's name (the key) in front: the caller never
    sees the launch replies, and "seed N was not passed" for one build alone explains a
    difference."""
    return [f"{name}: {text}" for name, run in runs.items() for text in run.get("warnings") or []]


def _run_both(runs: dict[str, tuple[str, str]], launch: dict, steps: list,
              tol: dict) -> tuple[dict, dict, dict]:
    """Run the scenario for each of the two runs {name: (binary, renderer)}, in order, and diff
    them; return both results and the diffs. An error's details say which run it ended ("run"; none
    when both were through) and the ids of the runs that were through ("finished"), and carry the
    warnings of every launch so far (issue #31)."""
    done: dict[str, dict] = {}
    try:
        for name, (binary, renderer) in runs.items():
            done[name] = _run_once(binary, launch, steps, renderer)
        a, b = done.values()
        return a, b, _diff_runs(a, b, tol)
    except (HarnessError, *_TOOL_ERRORS) as exc:
        e = exc if isinstance(exc, HarnessError) else as_harness_error(exc)
        failed = next((name for name in runs if name not in done), None)
        if done:
            e.details["finished"] = {name: r["id"] for name, r in done.items()}
        if failed:
            e.details["run"] = failed
            done[failed] = {"warnings": e.details.pop("launch_warnings", None)}
        if warned := _launch_warnings(done):
            e.details["launch_warnings"] = warned
        # a run that finished with a step outcome before the other one failed (G85-7), and the
        # failed run's own outcome when only its stop failed (W85-4)
        outcomes = {n: r["step_outcome"] for n, r in done.items() if r.get("step_outcome")}
        if failed and e.details.get("step_outcome"):
            outcomes[failed] = e.details.pop("step_outcome")
        if outcomes:
            e.details["step_outcomes"] = outcomes
        if e is exc:
            raise
        raise e from exc


def require_seed(launch: dict, binaries: list[str]) -> None:
    """--require-seed (issue #88): refuse, before any engine starts, an explicit "seed": 0 (no
    seed) or a build that cannot take the shared seed (launcher.check_takes_seed). The CLI (and
    so the MCP tools) runs it before compare / renderer_compare; a Python caller calls it."""
    if launch.get("seed") == 0:
        raise HarnessError(EXIT_REFUSED, 'launch has "seed": 0 (no seed) and --require-seed',
                           "drop one of the two")
    # sessions the launch never seeds (C88-8): qtFRED, and a multiplayer role
    if launch.get("kind", "game") != "game" or launch.get("role") is not None:
        raise HarnessError(EXIT_REFUSED, "a qtFRED or multiplayer launch takes no seed "
                           "(--require-seed)", "drop --require-seed")
    for binary in binaries:
        launcher.check_takes_seed(binary)


def compare(binary_a: str, binary_b: str, launch: dict, steps: list,
            tol: dict | None = None) -> dict:
    """Run the scenario on build A, then build B; return per-snapshot state and image diffs.

    tol: {"pos": metres, "hull": percentage points, "image": mean abs error 0..1};
    defaults 1.0 / 1.0 / 0.01. --require-seed: call require_seed() first (the CLI does).
    """
    tol = {**_DEFAULT_TOL, **(tol or {})}
    scenario.validate(steps)
    _need_magick()
    launch = shared_seed(launch)
    renderer = launch.get("renderer", "opengl")
    a, b, snaps = _run_both({"a": (binary_a, renderer), "b": (binary_b, renderer)}, launch, steps,
                            tol)
    # Where the two runs' states first parted, from the bridge's per-second trace: a pointer
    # for reading the snapshot differences, not part of the verdict (two builds may differ).
    return {"a": a["id"], "b": b["id"], "snapshots": snaps, **_verdict(a, b, snaps, tol),
            "trace": observe.trace_diff_or_error(a["id"], b["id"]), **_repeat_pair(a, b),
            "step_outcomes": {"a": a.get("step_outcome"), "b": b.get("step_outcome")},
            "warnings": _launch_warnings({"a": a, "b": b})}


def renderer_compare(binary: str, launch: dict, steps: list, tol: dict | None = None) -> dict:
    """Run the scenario on OpenGL, then Vulkan (needs a Vulkan driver; VK_ICD_FILENAMES is the
    caller's choice); return per-snapshot diffs and which renderer each run really used."""
    tol = {**_DEFAULT_TOL, **(tol or {})}
    scenario.validate(steps)
    _need_magick()
    launch = shared_seed(launch)
    a, b, snaps = _run_both({"opengl": (binary, "opengl"), "vulkan": (binary, "vulkan")}, launch,
                            steps, tol)
    displays = [a.get("display_server"), b.get("display_server")]
    # One binary path twice, so _repeat_pair's warning (builds that repeat differently) fires here
    # only if the file is replaced, or a scan failed, between the two runs, which it then rightly
    # reports (issue #31 item 1, QA CR-6/SL-5/XFA-6, WP-11). The pair is reported either way,
    # in compare's shape.
    out = {"opengl": a["id"], "vulkan": b["id"], "renderers": [a["renderer"], b["renderer"]],
           "displays": displays, "snapshots": snaps,
           "trace": observe.trace_diff_or_error(a["id"], b["id"]), **_repeat_pair(a, b),
           "step_outcomes": {"opengl": a.get("step_outcome"), "vulkan": b.get("step_outcome")},
           "warnings": _launch_warnings({"opengl": a, "vulkan": b})}
    for name, run in (("opengl", a), ("vulkan", b)):
        if run.get("step_outcome"):
            # renderer_compare has no verdict, so the finding is said where an agent reads first
            out["warnings"].append(f"{name}: {run['step_outcome']['message']}")
    for label, s in snaps.items():
        out["warnings"] += _picture_reasons(label, s["image"])
    if displays[0] != displays[1]:
        # QA XFA-6: a GPU-versus-software difference must not read as a renderer difference.
        out["warnings"].insert(0, "the runs used different displays (opengl: "
                               f"{displays[0]}, vulkan: {displays[1]}); give both the same "
                               "--display")
    return out


def _launch_object(text: str) -> dict:
    """Parse --launch: a JSON object, or EXIT_USAGE (a list gave a traceback, W88-10)."""
    launch = _json_arg(text, "launch")
    if not isinstance(launch, dict):
        raise HarnessError(EXIT_USAGE, "--launch must be a JSON object", 'e.g. {"mission": "x"}')
    return launch


def _json_arg(text: str, what: str):
    """Parse a JSON command-line argument or raise EXIT_USAGE."""
    try:
        return json.loads(text)
    except ValueError as e:
        raise HarnessError(EXIT_USAGE, f"--{what} is not valid JSON: {e}",
                           "check the quoting") from e


def _load_steps(path: str) -> list:
    """Read a scenario JSON file."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read scenario {path}: {e}", "a JSON list") from e


def _cfg_compare(p: argparse.ArgumentParser) -> None:
    """Add the `compare` verb's arguments."""
    p.add_argument("--a", required=True, help="engine build A")
    p.add_argument("--b", required=True, help="engine build B")
    p.add_argument("--launch", default="{}", help='JSON launch fields, e.g. {"mission": "x.fs2"}')
    p.add_argument("--steps", required=True, help="scenario JSON file")
    p.add_argument("--pos-tol", type=float, default=1.0)
    p.add_argument("--hull-tol", type=float, default=1.0)
    p.add_argument("--image-tol", type=float, default=0.01,
                   help="largest screenshot mean absolute error (0..1) still called identical")
    p.add_argument("--require-seed", action="store_true",
                   help="refuse, before any launch, a build that cannot take the shared seed")
    p.add_argument("--checks", metavar="FILE", help="a check file (guide checks): the reply also "
                   "has its verdict on each run")


@register("compare", "run one scenario on two builds and diff the snapshots", _cfg_compare)
def _cli_compare(args: argparse.Namespace) -> dict:
    """CLI wrapper for compare()."""
    launch, steps = _launch_object(args.launch), _load_steps(args.steps)
    wanted = checks.load(args.checks) if args.checks else None     # refused before any launch
    if args.require_seed:
        require_seed(launch, [args.a, args.b])
    out = compare(args.a, args.b, launch, steps,
                  {"pos": args.pos_tol, "hull": args.hull_tol, "image": args.image_tol})
    if wanted is not None:
        out["checks"] = {run: checks.judge_or_error(out[run], wanted) for run in ("a", "b")}
    return out


def _cfg_rc(p: argparse.ArgumentParser) -> None:
    """Add the `renderer_compare` verb's arguments."""
    p.add_argument("--binary", default=os.environ.get("FSO_BIN"))
    p.add_argument("--launch", default="{}")
    p.add_argument("--steps", required=True)
    p.add_argument("--require-seed", action="store_true",
                   help="refuse, before any launch, a build that cannot take the shared seed")


@register("renderer_compare", "run one scenario on OpenGL and Vulkan and diff them", _cfg_rc)
def _cli_rc(args: argparse.Namespace) -> dict:
    """CLI wrapper for renderer_compare()."""
    if not args.binary:
        raise HarnessError(EXIT_USAGE, "no engine binary", "pass --binary or export FSO_BIN")
    launch, steps = _launch_object(args.launch), _load_steps(args.steps)
    if args.require_seed:
        require_seed(launch, [args.binary])
    return renderer_compare(args.binary, launch, steps)
