"""mission_inspect: a mission file's ships, wings, goals and events, read without the engine.

WHY: a mission file is 65 KB of text in the middle case and up to 670 KB, and most of it is
coordinates, subsystems and briefings. This returns the names, classes, teams and conditions, in a
bounded reply. It reads the file only: no condition is evaluated and nothing is checked against
the tables (`validate` and `fred_check` do that).

The text is read by the engine's rules (parse/parselo.cpp strip_comments, mission/missionparse.cpp):
comments go unless they are inside double quotes, keys are matched in any letter case, and the
sections are looked for in the order the engine wants them. Two rules differ: a line behind a
`;;FSO x.y.z;;` tag is read whatever the version, where a build older than the tag skips it; and
a key is seen only at the start of a line, where FRED writes it.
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
_WRECK = "destroyed_before_start"
_FILE_BYTES = 2 * 1024 ** 2  # three times the largest mission seen; a hostile one costs memory
_CUE_CHARS = 200            # one condition, unless --name asks for it
# Quoted text, or a comment. In a block comment a quote still opens a string and a `;` still ends
# the line, `*/` included, as in the engine.
_BODY = r'(?:"[^"]*(?:"|\Z)|;;FSO\s[^;\n]*;;|;[^\n]*|[^";])*?'
_COMMENT = re.compile(r'("[^"]*(?:"|\Z))|;;FSO\s[^;\n]*;;|;[^\n]*|'
                      rf"/(?=\*){_BODY}(?:\*/|\Z)|!(?=\*){_BODY}(?:\*!|\Z)", re.S | re.I)
# Free text, whose lines may look like keys: a goal's or a message's, and FRED's notes on events.
_FREE = re.compile(r"^([ \t]*\$MessageNew:).*?(?:\$end_multi_text|\Z)|"
                   r"^[ \t]*\$Annotations Start.*?(?:\$Annotations End|\Z)", re.M | re.S | re.I)
_TOKEN = re.compile(r'"[^"]*"|[()]|[^\s()"]+')
# Each section's heading, then the key that starts one entry in it (missionparse.cpp
# parse_objects, parse_wings, parse_events, parse_goals).
_HEADINGS = (("ships", "Objects", "Name"), ("wings", "Wings", "Name"),
             ("events", "Events", "Formula"), ("goals", "Goals", "Type"),
             ("end", "Waypoints", None))
_DOCKED = re.compile(r"^[ \t]*\+Docked With:([^\n]*)", re.M | re.I)
_INVALID = re.compile(r"^[ \t]*\+Invalid\b", re.M | re.I)
_PROPS = re.compile(r"^[ \t]*#Props\b", re.M | re.I)     # optional, between #Wings and #Events


def strip_comments(text: str) -> str:
    """Return the text without its comments; quoted text and line ends stay."""
    return _COMMENT.sub(lambda m: m[1] or "\n" * m[0].count("\n"), text)


def _sections(text: str) -> dict[str, list[str]]:
    """Return {section: its entries' text}; refused when a section the engine needs is missing."""
    marks, at = [], 0
    for name, heading, key in _HEADINGS:
        m = re.compile(rf"^[ \t]*#{heading}\b", re.M | re.I).search(text, at)
        if not m:
            raise HarnessError(EXIT_REFUSED, f"no #{heading} section where a mission has one",
                               "is this a mission file (.fs2)?")
        marks.append((name, key, m.end()))
        at = m.end()
    out = {}
    for (name, key, start), (_, _, end) in itertools.pairwise(marks):
        if key:
            starts = re.compile(rf"^[ \t]*(?=\${key}:)", re.M | re.I)
            out[name] = starts.split(_PROPS.split(text[start:end])[0])[1:]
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


def _arrival(entry: str) -> dict:
    """Return a ship's or wing's arrival cue with what changes when it counts (see read)."""
    if _value(entry, "+Destroy At:"):
        return {_WRECK: True}
    out = {"arrival": _list(entry, "$Arrival Cue:")}
    if '"reinforcement"' in _list(entry, "+Flags:").lower():
        out["reinforcement"] = True             # called, it comes by the delay in #Reinforcements
    elif (delay := _value(entry, "+Arrival Delay:")) not in ("", "0"):
        out["arrival_delay"] = f"{delay} s"
    if _value(entry, "$Arrival Location:").lower() == "docking bay":
        out["arrival_from"] = _value(entry, "$Arrival Anchor:")
    return out


def _docked(entries: list[str]) -> dict[str, list[str]]:
    """Return {ship: the ships it starts docked with}, for both ships of each pair: the engine
    docks them from either one's line (missionparse.cpp mission_parse_set_up_initial_docks)."""
    names = {n.lower(): n for n in (_value(e, "$Name:") for e in entries)}
    out: dict[str, dict[str, None]] = {}        # a dict as a set that keeps its order
    for e in entries:
        for other in _DOCKED.findall(e):
            a = _value(e, "$Name:")
            b = names.get(other.strip().lower(), other.strip())
            out.setdefault(a, {})[b] = None
            out.setdefault(b, {})[a] = None
    return {ship: list(others) for ship, others in out.items()}


def _event(entry: str, before: str | None) -> dict:
    """Return an event's row; `before` is the name of the event before it in the file."""
    row = {"name": _value(entry, "+Name:"), "formula": _list(entry, "$Formula:")}
    wait = _value(entry, "+Chained:")
    if wait and before is not None:             # the first event has none to wait for
        unit = "ms" if "use msecs" in _list(entry, "+Event Flags:").lower() else "s"
        row["chained"] = f"{wait} {unit} after {before!r}"
    return row


def read(data: bytes) -> dict[str, list[dict]]:
    """Return {section: rows} for a mission file's bytes.

    A cue or formula is the file's, as written. These keys, there only where the file has them,
    change when it counts:
    - arrival_delay, from when the cue came true.
    - arrival_from: the ship whose bay it leaves; nothing arrives unless that ship is there (but a
      ship in no wing, due at the very start, is there anyway).
    - reinforcement: the cue only makes it ready to be called.
    - docked_with: ships that start docked arrive together, on the cue of the one that leads them;
      FRED gives the others the cue (false) (missionparse.cpp, "dock leader"). When the leader is a
      wreck the others never come. On a wing: ships outside it that its ships are docked with.
    - destroyed_before_start, in place of a cue: a wreck from the start, whatever the file's cue.
    - chained: the event is not looked at until the one before it in the file is true and has been
      for that long (after one that still repeats, usually at once; missiongoals.cpp
      mission_process_event).
    - starts_invalid: a goal the engine passes over until the mission validates it.
    A ship in a wing carries the wing's name and no cue of its own: the engine goes by the wing's
    (missionparse.cpp, Wings[wingnum].arrival_cue), unless the ship is a wreck.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")       # retail and older missions
    text = strip_comments(text.replace("\r\n", "\n").replace("\r", "\n"))
    found = _sections(_FREE.sub(r"\1", text))
    docked = _docked(found["ships"])
    wings = []
    for e in found["wings"]:
        members = re.findall(r'"([^"]*)"', _list(e, "$Ships:"))
        own = dict.fromkeys(members)
        others = list(dict.fromkeys(o for m in own for o in docked.get(m, ()) if o not in own))
        wings.append({"name": _value(e, "$Name:"), "waves": _value(e, "$Waves:"), "ships": members}
                     | _arrival(e) | ({"docked_with": others} if others else {}))
    wing_of = {s: w["name"] for w in wings for s in w["ships"]}
    ships = []
    for e in found["ships"]:
        row = {"name": _value(e, "$Name:"), "class": _value(e, "$Class:"),
               "team": _value(e, "$Team:")}
        wing, arrival = wing_of.get(row["name"]), _arrival(e)
        if wing:            # its own cue is not used; that it is a wreck stands
            arrival = {"wing": wing} | {k: v for k, v in arrival.items() if k == _WRECK}
        ships.append(row | arrival
                     | ({"docked_with": docked[row["name"]]} if row["name"] in docked else {}))
    goals = [{"name": _value(e, "+Name:"), "type": _value(e, "$Type:")}
             | ({"starts_invalid": True} if _INVALID.search(e) else {})
             | {"formula": _list(e, "$Formula:")} for e in found["goals"]]
    names = [None, *(_value(e, "+Name:") for e in found["events"])]
    events = [_event(e, before) for e, before in zip(found["events"], names, strict=False)]
    return {"ships": ships, "wings": wings, "goals": goals, "events": events}


def _clip(row: dict, most: int) -> dict:
    """Return the row with each text over `most` characters cut, saying how much is missing."""
    return {k: f"{v[:most]}... ({len(v) - most} more characters)"
            if isinstance(v, str) and len(v) > most else v for k, v in row.items()}


def _fit(row: dict, most: int, room: int) -> tuple[dict, int]:
    """Return the row, its texts cut to `most` characters or as much shorter as `room` asks (never
    under _CUE_CHARS), and its size as JSON."""
    while True:                                 # ends: `most` halves until it is _CUE_CHARS
        cut = _clip(row, most)
        size = len(json.dumps(cut)) + 2         # and the ", " after it
        if size <= room or most <= _CUE_CHARS:
            return cut, size
        most = max(most // 2, _CUE_CHARS)


def _named(row: dict, name: str | None) -> bool:
    """Say whether the row's name is `name` or matches it as a glob, in any letter case."""
    have = row["name"].lower()
    return name is None or have == name.lower() or fnmatch.fnmatchcase(have, name.lower())


def inspect(mission: str, mods: list[str], section: str | None = None,
            name: str | None = None) -> dict:
    """Return what the mission holds: a count for every section, then rows.

    With neither `section` nor `name`: all four, goals and events without their conditions.
    `section`: that one, with its conditions, long ones cut. `name` (one name or a glob, any letter
    case): the entries it matches, conditions as long as there is room for. The rows of a reply
    never pass _REPLY_CHARS together; left_out counts the matching rows there was no room for.
    """
    mods, skipped = paths.find_mods(mods), []
    data, source = find_mission(mission, mods, paths.fs2path(), skipped)
    if len(data) > _FILE_BYTES:
        raise HarnessError(EXIT_REFUSED, f"{mission} is {len(data)} bytes; a mission is read up to "
                           f"{_FILE_BYTES}", "is this a mission file (.fs2)?")
    rows = read(data)
    out = {"mission": mission, "source": source, "counts": {s: len(rows[s]) for s in rows}}
    picked = {s: [r for r in rows[s] if _named(r, name)] for s in SECTIONS if section in (None, s)}
    if name is not None and not any(picked.values()):
        raise HarnessError(EXIT_NOT_FOUND, f"nothing named {name[:200]!r} in {mission}",
                           "names are matched whole; use * for a part, e.g. 'Alpha*'")
    left, left_out = _REPLY_CHARS, {}
    waiting = sum(1 for found in picked.values() if found)
    for s, found in picked.items():
        out[s] = []
        room = left // max(waiting, 1)              # what one section leaves goes to the next
        waiting -= bool(found)
        for full in found:
            row = full if section or name else {k: v for k, v in full.items()
                                                if k not in ("formula", "chained")}
            row, size = _fit(row, _REPLY_CHARS if name else _CUE_CHARS, room)
            if size > room:
                left_out[s] = len(found) - len(out[s])
                break
            out[s].append(row)
            room, left = room - size, left - size
    if left_out:
        out["left_out"] = left_out
        out["hint"] = "narrow with section, or name (a glob)"
    return out | ({"skipped_archives": skipped} if skipped else {})


def _cfg(p: argparse.ArgumentParser) -> None:
    """Add the `mission_inspect` verb's arguments."""
    p.add_argument("mission", help="name in data/missions (also found inside .vp) or a path")
    p.add_argument("--mods", default="")
    p.add_argument("--section", choices=SECTIONS, help="only this one, with its conditions")
    p.add_argument("--name", help="only entries with this name (or a glob); conditions uncut if "
                                  "they fit")


@register("mission_inspect", "read a mission file's ships, wings, goals and events", _cfg)
def _cli(args: argparse.Namespace) -> dict:
    """CLI wrapper for inspect()."""
    return inspect(args.mission, [m for m in args.mods.split(",") if m], args.section, args.name)
