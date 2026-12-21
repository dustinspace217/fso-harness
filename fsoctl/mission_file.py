"""mission_inspect: a mission file's ships, wings, goals and events, read without the engine.

WHY: a mission file is 65 KB of text in the middle case and up to 670 KB, and most of it is
coordinates, subsystems and briefings. This returns the names, classes, teams and conditions, in a
bounded reply. It reads the file only: no condition is evaluated and nothing is checked against
the tables (`validate` and `fred_check` do that).

The text is read by the engine's rules (parse/parselo.cpp strip_comments, mission/missionparse.cpp):
comments go unless they are inside double quotes, keys are matched in any letter case, and the
sections are looked for in the order the engine wants them. One rule differs: a line behind a
`;;FSO x.y.z;;` tag is read whatever the version, where a build older than the tag skips it.
"""
import argparse
import fnmatch
import itertools
import json
import re

from . import paths
from .cli import register
from .errors import EXIT_NOT_FOUND, EXIT_REFUSED, HarnessError
from .fred import find_mission

SECTIONS = ("wings", "goals", "events", "ships")    # the order they are given room in the reply
_REPLY_CHARS = 16_000       # all rows of one reply together, as JSON text
_CUE_CHARS = 200            # one condition, unless --name asks for it
_COMMENT = re.compile(r'("[^"]*(?:"|\Z))|;;FSO\s[^;\n]*;;|;[^\n]*|/\*.*?(?:\*/|\Z)|'
                      r"!\*.*?(?:\*!|\Z)", re.S | re.I)
_TOKEN = re.compile(r'"[^"]*"|[()]|[^\s()"]+')
# Each section's heading, then the key that starts one entry in it (missionparse.cpp
# parse_objects, parse_wings, parse_events, parse_goals); #Props is optional.
_HEADINGS = (("ships", "Objects", "Name"), ("wings", "Wings", "Name"), ("props", "Props", None),
             ("events", "Events", "Formula"), ("goals", "Goals", "Type"),
             ("end", "Waypoints", None))


def strip_comments(text: str) -> str:
    """Return the text without its comments; quoted text and line ends stay."""
    return _COMMENT.sub(lambda m: m[1] or "\n" * m[0].count("\n"), text)


def _sections(text: str) -> dict[str, list[str]]:
    """Return {section: its entries' text}; refused when a section the engine needs is missing."""
    marks, at = [], 0
    for name, heading, key in _HEADINGS:
        m = re.compile(rf"^[ \t]*#{heading}\b", re.M | re.I).search(text, at)
        if m:
            marks.append((name, key, m.end()))
            at = m.end()
        elif name != "props":
            raise HarnessError(EXIT_REFUSED, f"no #{heading} section where a mission has one",
                               "is this a mission file (.fs2)?")
    out = {}
    for (name, key, start), (_, _, end) in itertools.pairwise(marks):
        if key:
            starts = re.compile(rf"^[ \t]*(?=\${key}:)", re.M | re.I)
            out[name] = starts.split(text[start:end])[1:]
    return out


def _value(entry: str, key: str) -> str:
    """Return the rest of the line after `key` ("" when the entry has no such key)."""
    m = re.search(rf"^[ \t]*{re.escape(key)}[ \t]*([^\n]*)", entry, re.M | re.I)
    return m[1].strip() if m else ""


def _list(entry: str, key: str) -> str:
    """Return the bracketed expression after `key` on one line, with single blanks ("" if none)."""
    m = re.search(rf"^[ \t]*{re.escape(key)}\s*(?=\()", entry, re.M | re.I)
    out, depth = "", 0
    for t in _TOKEN.finditer(entry, m.end()) if m else ():
        depth += {"(": 1, ")": -1}.get(t[0], 0)
        out += t[0] if t[0] == ")" or out[-1:] in ("", "(") else " " + t[0]
        if depth == 0:
            break
    return out


def read(data: bytes) -> dict[str, list[dict]]:
    """Return {section: rows} for a mission file's bytes.

    A ship in a wing carries the wing's name and no arrival cue of its own: the engine goes by
    the wing's (missionparse.cpp, Wings[wingnum].arrival_cue).
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")       # retail and older missions
    found = _sections(strip_comments(text.replace("\r\n", "\n").replace("\r", "\n")))
    wings = [{"name": _value(e, "$Name:"), "waves": _value(e, "$Waves:"),
              "ships": re.findall(r'"([^"]*)"', _list(e, "$Ships:")),
              "arrival": _list(e, "$Arrival Cue:")} for e in found["wings"]]
    wing_of = {s.lower(): w["name"] for w in wings for s in w["ships"]}
    ships = []
    for e in found["ships"]:
        row = {"name": _value(e, "$Name:"), "class": _value(e, "$Class:"),
               "team": _value(e, "$Team:")}
        wing = wing_of.get(row["name"].lower())
        ships.append(row | ({"wing": wing} if wing else {"arrival": _list(e, "$Arrival Cue:")}))
    return {"ships": ships, "wings": wings,
            "goals": [{"name": _value(e, "+Name:"), "type": _value(e, "$Type:"),
                       "formula": _list(e, "$Formula:")} for e in found["goals"]],
            "events": [{"name": _value(e, "+Name:"), "formula": _list(e, "$Formula:")}
                       for e in found["events"]]}


def _clip(row: dict, most: int) -> dict:
    """Return the row with each text over `most` characters cut, saying how much is missing."""
    return {k: f"{v[:most]}... ({len(v) - most} more characters)"
            if isinstance(v, str) and len(v) > most else v for k, v in row.items()}


def inspect(mission: str, mods: list[str], section: str | None = None,
            name: str | None = None) -> dict:
    """Return what the mission holds: a count for every section, then rows.

    With neither `section` nor `name`: all four, goals and events by name only. `section`: that
    one, with its conditions, long ones cut. `name` (a glob, any letter case): the entries it
    matches, conditions in full. The rows of a reply never pass _REPLY_CHARS together; left_out
    counts the matching rows there was no room for.
    """
    skipped: list[dict] = []
    data, source = find_mission(mission, mods, paths.fs2path(), skipped)
    rows = read(data)
    out = {"mission": mission, "source": source, "counts": {s: len(rows[s]) for s in rows}}
    wanted = [s for s in SECTIONS if section in (None, s)]
    left, left_out = _REPLY_CHARS, {}
    for i, s in enumerate(wanted):
        room = left // (len(wanted) - i)            # what one section leaves goes to the next
        picked = [r for r in rows[s]
                  if name is None or fnmatch.fnmatchcase(r["name"].lower(), name.lower())]
        out[s] = []
        for full in picked:
            row = _clip({k: v for k, v in full.items() if k != "formula" or section or name},
                        _REPLY_CHARS // 2 if name else _CUE_CHARS)
            size = len(json.dumps(row))
            if size > room:
                left_out[s] = len(picked) - len(out[s])
                break
            out[s].append(row)
            room, left = room - size, left - size
    if name is not None and not any(out[s] or s in left_out for s in wanted):
        raise HarnessError(EXIT_NOT_FOUND, f"nothing named {name[:200]!r} in {mission}",
                           "names are matched whole; use * for a part, e.g. 'Alpha*'")
    if left_out:
        out["left_out"] = left_out
        out["hint"] = "narrow with section, or name (a glob)"
    return out | ({"skipped_archives": skipped} if skipped else {})


def _cfg(p: argparse.ArgumentParser) -> None:
    """Add the `mission_inspect` verb's arguments."""
    p.add_argument("mission", help="name in data/missions (also found inside .vp) or a path")
    p.add_argument("--mods", default="")
    p.add_argument("--section", choices=SECTIONS, help="only this one, with its conditions")
    p.add_argument("--name", help="only entries with this name (a glob), conditions in full")


@register("mission_inspect", "read a mission file's ships, wings, goals and events", _cfg)
def _cli(args: argparse.Namespace) -> dict:
    """CLI wrapper for inspect()."""
    return inspect(args.mission, [m for m in args.mods.split(",") if m], args.section, args.name)
