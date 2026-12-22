"""Pre-send check for agent Lua: refuse the API mistakes that kill the engine.

WHY this exists: in FSO an API mistake in Lua (an index the API lacks, an argument of the wrong
type) throws os::dialogs::LuaErrorException, a C++ exception that `pcall` cannot catch; under
-noninteractive it ends the whole engine (probe-results section 19, observed three times in the
2026-10-12 demo). Two of those three were visible in the code text before it was ever sent:
`ba.getControlMode` (no such function) and `ci:useButtonControl(...)` (a colon call on a function
whose binding takes no self). The third, `.Name` read on a weapon handle, is a matter of what
the handle is: this module sees that only where the text settles it (check 4), so the MCP
instructions keep the rule to ask getBreedName() first.

What it checks, against this build's own scripting.json (the api_docs cache):
  1. `<lib>.<name>`, `<lib>:<name>` or `<lib>["<name>"]` for the libraries in _CHECKED_LIBS
     (short or full name, e.g. ba / Base) where <name> is not a member of that library, read,
     written or defined: libraries are userdata and take no new names (scripting/ade.cpp,
     ade_lib), so `mn.foo = 1`, `function mn.foo()`, `function mn:foo()` and `mn["foo"] = 1` each
     end the engine (probe-results section 19; until 2026-12-21 this check let them through and
     its message advised the last). Skipped for a library's name the code gives a value of its
     own (a local, a parameter, a loop variable, `ba =`), or another file of the call sets as a
     global; and for a full name any text of the call gives a member the library lacks
     (`Mission.phase = 2`), which may be a table an earlier call made.
     Refused, though it works: a name replaced by an earlier call when this one only reads it,
     writes deeper than one key or first in a list (a short name: any use), or replaced by way of
     _G["ba"] or rawset. Passed, though fatal: the library under another name
     (`local m = mn; m.foo = 1`, `_G.mn.foo`), and a key that is a variable, a [[long string]] or
     has an escape in it.
  2. Colon calls (with parentheses or the string/table call forms) on the control_info functions
     whose C++ bindings parse no self argument.
  3. Handle members that exist nowhere: `x.Field` with a capitalised name (FSO properties are
     PascalCase) and `x:method(...)` calls, where the name is a member of no class or library in
     this build's API, is not defined by the code (assignment, table-constructor key, `function
     x:name`), does not follow a list that takes a name (`mn.Ships.Alpha`, list_names), and is not
     a Lua string method. A misspelt field aborted the engine
     (`Stats.MissionPrimaryFriendlyHits`, 2026-10-15) and an invented method raised a Lua error
     (`ship:isWarpingOut`).
  4. A real member on the wrong kind of handle, where the text settles the kind (lua_types.py):
     `Linked` is on weaponbanktype, not weaponbank, and reading it on a bank aborted the engine
     (2026-10-15). Limit: a handle the text does not settle passes (a global, a parameter, a loop
     variable, a call's result, a local with values of two kinds), and so does `.Name` on a
     missile reached through `Target`, which the API calls an object, as a ship is.
All run on the code with comments and string literals blanked, so text inside them never matches
(a key in brackets is read from the code itself, where the brackets are code). Files the code
loads with loadfile / dofile and a literal absolute path ("..." or '...' or a [[long string]],
with or without parentheses) are checked too, one level deep. Every other load is reported back
as not checked, so a "passed" never overstates what was looked at (issue #86): a path built at
run time (a variable, a concatenation), a relative or network path, a file that could not be
read, code from loadstring / load (text built at run time), modules from require, a loader used
as a value (`local f = dofile`), a loader reached through _G, rawget, getfenv or package, sexp
text given to mn.runSEXP / evaluateSEXP / evaluateNumericSEXP that is not a literal or holds
"eval" (script-eval runs Lua) unless it is literals with names only inside !...! slots, and
whatever a read file loads in turn. A local that reuses a loader's name is listed wherever it is
used. FSO opens every standard Lua library (scripting/lua.cpp, luaL_openlibs), so all five
loaders exist in the engine. A file already read at the first level is not listed again when
another read file loads it. Still unseen: a loader reached by an alias the text does not show.
"""
import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

from . import lua_types

# Libraries the check applies to. WHY an allowlist and not "every library": short names such as
# opt, ts, gl, ui, parse or async are also common names of the code's own, so checking them would
# refuse valid code (QA CR-2). These are the
# libraries agents call constantly and whose names are not ordinary words. io is FSO's Controls
# library, installed over Lua's standard io (scripting/api/libs/controls.cpp:23, lua.cpp:236-239),
# so `io.write` is exactly the kind of habit this check exists for (QA CR-8).
_CHECKED_LIBS = frozenset({"ba", "mn", "gr", "hu", "ad", "ca", "cf", "tb", "io"})

# control_info functions whose bindings parse their arguments with no self handle:
# control_info.cpp:335 ("|iiii"), :354 ("i|s"), :387 ("i"), :401 ("s"). A colon call shifts
# every argument.
_NO_SELF = ("accessButtonInfo", "useButtonControl", "getButtonControlName",
            "getButtonControlNumber")
_COLON_NO_SELF = re.compile(r":\s*(" + "|".join(_NO_SELF) + r")\b")
_CALL_OPENERS = "(\"'[{"            # what may follow a function name in a Lua call

# `name.member`, not preceded by a word character, ":" or a single "." (that would be a field of
# something else), but allowed right after the ".." concatenation operator (QA CR-1).
_LIB_USE = re.compile(r"(?:(?<=\.\.)|(?<![\w.:]))([A-Za-z_]\w*)\s*[.:]\s*([A-Za-z_]\w*)")
_LIB_KEY = re.compile(r"(?:(?<=\.\.)|(?<![\w.:]))([A-Za-z_]\w*)\s*"
                      r"\[\s*(?:([\"'])([^\"'\\\n]*)\2|(\d+))\s*\]")
_SET = re.compile(r"\s*=(?!=)")
_DECLARE = re.compile(r"(?<![\w.:])([A-Za-z_]\w*)\s*\.\s*([A-Za-z_]\w*)\s*=(?!=)"
                      r"|\bfunction\s+([A-Za-z_]\w*)\s*[.:]\s*([A-Za-z_]\w*)")
# A loader's name as a name of its own (not a field such as ba.load or a method x:load), found in
# the blanked text, so a mention in a comment or string is not a load (QA CR-6).
# Right after "..", the concatenation operator, a name is a name too (QA CR-1's rule for
# _LIB_USE; C86-2).
_LOADER = re.compile(r"(?:(?<=\.\.)|(?<![\w.:]))(loadfile|dofile|loadstring|load|require)\b")
# A loader reached by another name (C86-11): _G.dofile, a computed global (_G[...]), rawget,
# getfenv, and package's loaders. Listed, never read.
_OTHER_LOADER = re.compile(r"(?:(?<=\.\.)|(?<![\w.:]))(?:_G\s*\.\s*(?:loadfile|dofile|loadstring|"
                           r"load|require)\b|_G\s*\[|rawget\s*\(\s*_G\b|getfenv\b|"
                           r"package\s*\.\s*(?:loaders|loadlib|preload|loaded)\b|"
                           r"debug\s*\.\s*(?:getregistry|getfenv|getupvalue)\b|"
                           # the sexp runners by a computed key (H86-2)
                           r"(?:mn|Mission)\s*\[)")
# FSO's own ways to run sexp text, which can hold script-eval and so run Lua the check never
# reads (a compile error in it aborts the engine, probe-results section on script-eval; C86-5).
# The library by either name (mn or Mission), after ".." too, and with or without parentheses
# (`mn.runSEXP"( ... )"` takes one literal): no lookahead for "(" (G86-2). Used as a value
# (`local r = mn.runSEXP`) it has no literal argument, so it is listed.
_SEXP_RUN = re.compile(r"(?:(?<=\.\.)|(?<![\w.:]))(?:_G\s*\.\s*)?(?:mn|Mission)\s*\.\s*"
                       r"(evaluateSEXP|evaluateNumericSEXP|runSEXP)\b")
# A loader's name being declared, not used (C86-3): `function load(`, `local function load(`,
# an assignment target or table key (`load = 5`), or a parameter (`function f(require)`).
# "function" as a word of its own, not inside a name such as my_function (G86-1)
_DECLARED_BEFORE = re.compile(r"(?<![\w.:])function\s+$"
                              r"|(?<![\w.:])function\b\s*[\w.:]*\s*\([^()]*$")
_ASSIGNED_AFTER = re.compile(r"\s*=(?!=)")
_UNCHECKED_MAX = 20      # loads listed as not checked; the rest are counted
_LOOK = 200              # characters looked at around a load: back for a declaration, on for ")"
# Sexp text built at run time is read when it is quoted literals joined by ".." with run-time
# pieces only inside !...! name slots: the first literal names the operator, every run-time
# piece sits between a literal ending in "!" and one starting with "!", the text ends with a
# literal, and "eval" appears nowhere in the argument (W86-1, the repo's own examples; I86-1/2:
# a piece outside a name slot, or a long string, could carry script-eval). Numbers built in
# (`"( has-time-elapsed " .. t .. " )"`) are listed: noise, not a miss.
_SEXP_OP = re.compile(r"\s*\(\s*[A-Za-z][\w-]*")
_SEXP_PIECE = re.compile(r"\s*([\"'])((?:(?!\1)[^\n\\])*)\1\s*")
_FILE_LOADERS = ("loadfile", "dofile")       # take a path the check can read
# A path literal right after the loader, read from the ORIGINAL text at the blanked text's
# offsets: optional "(", then "..." / '...' (no escapes but a doubled backslash, see _path_of),
# then ")" or "," when there was a "(", or nothing when the call has no parentheses.
_QUOTED = re.compile(r"\s*(\(?)\s*([\"'])((?:(?!\2)[^\n])*)\2\s*")
_LONG_ARG = re.compile(r"\s*(\(?)\s*\[(=*)\[")
_FILE_MAX_BYTES = 1 << 20      # larger "scripts" are not checked (and not read beyond this)
_FILES_MAX = 20                # loaded files checked per call
_REPORT_MAX = 10               # problems listed in a refusal; the rest are counted
_LONG_OPEN = re.compile(r"\[(=*)\[")
# Check 3. A capitalised field after an expression (not after "..", the concatenation operator),
# and a colon call followed by a call opener.
# The owner is a lookbehind, not consumed: consuming it skipped every second link of a chain, so
# me.Stats.MissionPrimaryFriendlyHits (the crash this check exists for) passed (red test).
_FIELD_USE = re.compile(r"(?<=[\w)\]])\s*\.(?!\.)\s*([A-Z]\w*)")
# The name just before a field's dot, with the dot before that name if it has one, for list_names;
# and an assignment to a plain name with, as group 2, the last name of `lib.Name` when that is the
# whole of its value or an `or` follows (none for any other, and none in a list of values, which may
# belong to another name).
_LINK_BEFORE = re.compile(r"((?:(?<!\.)\.)?)\s*(\w+)\Z")      # the dot of `a.b`, not of `a .. b`
_ASSIGNED = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\s*=(?!=)\s*"
                       r"(?:\w+\s*\.\s*(\w+)\b(?!\s*(?:[.:\[(,=~<>]|and\b)))?")
# hv holds whatever variables the running hook passes (hv.Ship, hv.Killer, hv.Beam...), so its
# members are not in the API listing.
_DYNAMIC_LIBS = frozenset({"hv", "HookVariables"})
# A string-argument call (s:f"x") is not seen: string literals are blanked before matching.
_METHOD_USE = re.compile(r"[\w)\]]\s*:\s*([A-Za-z_]\w*)\s*[(\"'{\[]")
_CTOR_KEY = re.compile(r"[{,;]\s*([A-Za-z_]\w*)\s*=(?!=)")
_ANY_KEY_SET = re.compile(r"\.\s*([A-Za-z_]\w*)\s*=(?!=)")
# A name the code builds as a table (`t = {`, `t = t or {`, `local t = {`): its keys are the
# code's own (A1.cfg.Kp read as `A1.cfg.Kp or 17`), not API members.
_TABLE_ROOT = re.compile(r"(?<![\w.:])([A-Za-z_]\w*)\s*=\s*(?:[A-Za-z_][\w.]*\s+or\s+)?\{")
_CHAIN_BACK = 200       # characters scanned back from a field to find the chain's root name
_FUNC_DEF = re.compile(r"\bfunction\s+[\w.]+[.:]([A-Za-z_]\w*)")
# Lua 5.1 string methods (s:lower() and friends); FSO adds no others to strings.
_STRING_METHODS = frozenset({"byte", "char", "dump", "find", "format", "gmatch", "gsub", "len",
                             "lower", "match", "rep", "reverse", "sub", "upper"})


def strip_comments_and_strings(code: str) -> str:
    """Return code with every comment and string literal blanked out.

    Handles -- line comments, --[[ ]] / --[==[ ]==] block comments, "..." and '...' with
    backslash escapes, and [[ ]] / [==[ ]==] long strings. One pass, left to right; each step
    moves i forward, so the loop is bounded by len(code). An unterminated block comment or long
    string runs to the end of the text; an unterminated short string stops at the end of its line
    (the engine would reject either). Newlines are kept, so offsets stay valid.
    """
    out, n = list(code), len(code)
    i = 0
    while i < n:
        c = code[i]
        long_open = _LONG_OPEN.match(code, i) if c == "[" else None
        if code.startswith("--", i):
            m = _LONG_OPEN.match(code, i + 2)
            if m:
                close = code.find("]" + m.group(1) + "]", m.end())
                end = n if close < 0 else close + len(m.group(1)) + 2
            else:
                nl = code.find("\n", i)
                end = n if nl < 0 else nl
        elif c in "\"'":
            j = i + 1
            while j < n and code[j] != c and code[j] != "\n":
                j += 2 if code[j] == "\\" else 1
            end = min(j + 1, n)
        elif long_open:
            close = code.find("]" + long_open.group(1) + "]", long_open.end())
            end = n if close < 0 else close + len(long_open.group(1)) + 2
        else:
            i += 1
            continue
        for k in range(i, end):
            if out[k] != "\n":
                out[k] = " "
        i = end
    return "".join(out)


def library_members(api: dict) -> dict[str, set[str]]:
    """Return {library name: member names} for the checked libraries, by short AND full name."""
    libs = {}
    for el in api.get("elements", []):
        short = el.get("shortName")
        if el.get("type") == "library" and short in _CHECKED_LIBS:
            members = {c["name"] for c in el.get("children", []) if "name" in c}
            libs[short] = members
            libs[el["name"]] = members
    return libs


def api_names(api: dict) -> set[str]:
    """Return every member name of every class and library in the API (and the names themselves).

    At any depth: a library can hold libraries (ui.MultiGeneral.NetPlayers is three down). Until
    2026-12-21 this read two levels, and a capitalised field or a colon call with a name below them
    was refused though it works. Among those are three that work in a loadout screen only
    (ui.ShipWepSelect.Ship_Pool, Weapon_Pool, Loadout_Wings; the guide's campaign section): the
    text does not say when it runs, so they pass.
    """
    return {el[key] for el in _entries(api) for key in ("name", "shortName") if el.get(key)}


def _entries(api: dict) -> list[dict]:
    """Return every entry of the API's tree, whatever its depth."""
    out = list(api.get("elements", []))
    for el in out:                           # grows while it is walked, and ends: a finite tree
        out += el.get("children") or []
    return out


def declared_keys(texts: list[str]) -> set[str]:
    """Return every key the code defines anywhere: t.k = ..., { k = ... }, function t:k / t.k."""
    keys = set()
    for bare in texts:
        for m in _DECLARE.finditer(bare):
            keys.add(m.group(2) or m.group(4))
        keys.update(m.group(1) for m in _CTOR_KEY.finditer(bare))
        keys.update(m.group(1) for m in _FUNC_DEF.finditer(bare))
        keys.update(m.group(1) for m in _ANY_KEY_SET.finditer(bare))
    return keys


def table_roots(texts: list[str]) -> set[str]:
    """Return the names the code builds as tables (see _TABLE_ROOT)."""
    return {m.group(1) for bare in texts for m in _TABLE_ROOT.finditer(bare)}


def _chain_root(bare: str, dot: int) -> str:
    """Return the first name of the dotted chain ending just before offset `dot` ("" if none).

    Walks back one link at a time (blanks, a name, blanks, a single dot), at most _CHAIN_BACK
    characters; blanks count only next to a dot, so `if hv.Weapon` gives "hv", not "if".
    """
    i, stop, root = dot, max(0, dot - _CHAIN_BACK), ""
    while i > stop:
        j = i
        while j > stop and bare[j - 1] in " \t":
            j -= 1
        k = j
        while k > stop and (bare[k - 1].isalnum() or bare[k - 1] == "_"):
            k -= 1
        if k == j:
            break                                    # no name here: a call, an index, or start
        root = bare[k:j]
        while k > stop and bare[k - 1] in " \t":
            k -= 1
        if k > stop and bare[k - 1] == "." and not (k - 1 > stop and bare[k - 2] == "."):
            i = k - 1                                # one more link to the left
        else:
            break
    return root


def list_names(types: lua_types.Api, texts: list[str]) -> set[str]:
    """Return the names after whose dot comes a name of the mission's or the tables', not of the
    API: the lists that take a name as the key (mn.Ships, ba.GameEvents, tb.ShipClasses:
    types.open), and the variables that the call's texts set to one and to nothing else
    (`local e = ba.GameEvents`; a parameter or a loop variable of that name is something else).
    The lists come with a dot before them (".Ships"), as they are members and a variable is not:
    `local Ships = mn.Ships[1]` is a ship. `mn.Ships.Alpha` is `mn.Ships["Alpha"]`, and one that is
    not in the list gives an invalid handle, no error (run on a 26.3 build, 2026-12-21)."""
    lists = {key.rsplit(".", 1)[1] for key in types.open if "." in key}   # "lib Mission.Ships"
    given: dict[str, bool] = {}                           # variable -> set to nothing but lists
    for bare in texts:
        for m in _ASSIGNED.finditer(bare):
            given[m[1]] = given.get(m[1], True) and m[2] in lists
    other = set().union(*map(lua_types.not_followed, texts), *map(lua_types.set_in_g, texts))
    return {f".{name}" for name in lists} | {name for name, only in given.items() if only} - other


def member_problems(bare: str, names: set[str], keys: set[str],
                    roots: frozenset[str] | set[str] = frozenset(),
                    lists: frozenset[str] | set[str] = frozenset()) -> list[str]:
    """Return one message per field or method name that exists nowhere (check 3; empty = clean).

    Receives the blanked code, the API's names, the keys the code defines, the names it builds as
    tables (fields under those are skipped) and the names of lists (list_names; what follows one is
    skipped). Still refused though they work, for want of knowing what the text's name is: a name
    after a dot on any other handle whose index takes one (a ship's subsystem, `me.Turret01`; a
    model's `model.Submodels.Turret01`), and one after a list that reached its variable any other
    way than `x = lib.List` (`a, b = mn.Ships, mn.Wings`; `E = E or ba.GameEvents`; a parameter; an
    earlier call). The message says to use brackets.
    """
    found = set()
    for m in _FIELD_USE.finditer(bare):
        name = m.group(1)
        if _chain_root(bare, m.start()) in roots | _DYNAMIC_LIBS:
            continue
        link = _LINK_BEFORE.search(bare, max(0, m.start() - _CHAIN_BACK), m.start())
        if name not in names and name not in keys and not (link and link[1] + link[2] in lists):
            found.add(f".{name}: no class or library in this build's API has a member '{name}' "
                      "(check the handle's class in api_docs scripting.lua; the own name of a "
                      'ship, an event or a subsystem goes in brackets, as in mn.Ships["Alpha 1"], '
                      "but brackets do not make a misspelt member safe)")
    for m in _METHOD_USE.finditer(bare):
        name = m.group(1)
        # The no-self control_info functions are API names; check 2 reports their colon misuse.
        if (name not in names and name not in keys and name not in _STRING_METHODS
                and name not in _NO_SELF):
            found.add(f":{name}(): no class or library in this build's API has a method "
                      f"'{name}' (check the handle's class in api_docs scripting.lua)")
    return sorted(found)


def _not_said(kinds: list[str], nowhere: list[str]) -> list[str]:
    """Return check 4's findings without those on a member check 3 reported as existing nowhere."""
    said = {re.match(r"[.:]\w+", p)[0] for p in nowhere}
    return [p for p in kinds if re.match(r"[.:]\w+", p)[0] not in said]


def own_tables(code: str, bare: str, libs: dict[str, set[str]]) -> set[str]:
    """Return the libraries' full names the text gives a member the library lacks. WHY: Mission or
    Graphics may be a table an earlier call made, and code that writes to it says so; the engine's
    own would end on that write. Every other use of the name in the call is let through with it."""
    writes = {(m[1] or m[3], m[2] or m[4]) for m in _DECLARE.finditer(bare)}
    writes |= {(m[1], m[3] if m[4] is None else m[4]) for m in _LIB_KEY.finditer(code)
               if bare[m.start(1)] != " " and _SET.match(bare, m.end())}
    return {lib for lib, name in writes
            if lib in libs and lib not in _CHECKED_LIBS and name not in libs[lib]}


def problems_in(code: str, bare: str, libs: dict[str, set[str]],
                taken: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Return one message per refusable mistake in this code (empty list = clean).

    Receives the original code, the same code blanked by strip_comments_and_strings (offsets
    match), the library members, and the names the call's other texts give a value.
    """
    found, bound = [], taken | lua_types.bound(bare) | own_tables(code, bare, libs)
    uses = [(m[1], m[2], f"{m[1]}.{m[2]}") for m in _LIB_USE.finditer(bare)]
    # the key is read from the original code; blanked there, it is in a comment or a string
    uses += [(m[1], m[3] if m[4] is None else m[4], m[0]) for m in _LIB_KEY.finditer(code)
             if bare[m.start(1)] != " "]
    for lib, name, said in uses:
        if lib in libs and name not in libs[lib] and lib not in bound:
            found.append(f"{said}: this build's '{lib}' library has no '{name}', and "
                         "libraries take no new names (keep your own in a table of yours)")
    for m in _COLON_NO_SELF.finditer(bare):
        # What follows the name is read from the ORIGINAL code: in the blanked copy a string
        # argument (ci:f"X") is spaces. The scan stops at the first non-blank, so it is bounded.
        k = m.end()
        while k < len(code) and code[k] in " \t\r\n":
            k += 1
        if k < len(code) and code[k] in _CALL_OPENERS:
            found.append(f":{m.group(1)}: this binding takes no self; call it with a dot, "
                         f"e.g. ci.{m.group(1)}(...)")
    return sorted(set(found))


# Whether a loaded path is absolute, by this OS's rule ("/x" on Linux, "C:/x" or "C:\x" on
# Windows). A module-level name so tests can run the Windows rule on Linux.
_is_absolute = os.path.isabs


def _followed(path: str) -> bool:
    """True for a path the check reads: absolute by this OS's rule, and not one that starts with
    two separators. WHY not those (QA Plan B, SA-9): on Windows that is a share on another
    machine, and opening it means contacting that machine as the user (by Windows' path rules;
    not run here), before the code that names it has been allowed to run. Such a load is listed
    as unchecked, on every system."""
    network = len(path) > 1 and path[0] in "/\\" and path[1] in "/\\"
    return _is_absolute(path) and not network


def _path_of(literal: str) -> str:
    """Return the path a Lua string literal names: in Lua source a backslash is written
    twice, and the file the engine opens has one."""
    return literal.replace("\\\\", "\\")


def _literal_arg(code: str, bare: str, at: int, lines: bool = False) -> str | None:
    r"""Return the literal passed to the call whose name ends at `at`, or None when the argument
    is anything else (a variable, a concatenation, a call, no argument at all), or a quoted
    literal with an escape other than a doubled backslash: Lua turns "C:\mods" into "C:mods",
    so reading it as written would check another file than the engine opens (C86-10)."""
    # Without parentheses a Lua call takes exactly one literal (`dofile "x" .. y` is
    # `(dofile "x") .. y`), so that literal is the whole argument; inside parentheses the
    # literal must end the argument (`dofile("x" .. y)` is a path built at run time).
    q = _QUOTED.match(code, at)
    if q:
        # the closing character is read where comments are blanked (H86-4); same offsets
        closed = not q.group(1) or bare[q.end():q.end() + _LOOK].lstrip()[:1] in (")", ",")
        plain = "\\" not in q.group(3).replace("\\\\", "")
        return _path_of(q.group(3)) if closed and plain else None
    m = _LONG_ARG.match(code, at)
    if not m:
        return None
    close = code.find("]" + m.group(2) + "]", m.end())
    if close < 0:
        return None
    text = code[m.end():close]
    # Lua drops a newline that comes right after the opening bracket
    text = text[1:] if text.startswith("\n") else text
    after = bare[close + len(m.group(2)) + 2:close + len(m.group(2)) + _LOOK].lstrip()[:1]
    closed = not m.group(1) or after in (")", ",")
    # a path has no line break; sexp text may span lines (lines=True, G86-5)
    return text if closed and (lines or "\n" not in text) else None


def _built_sexp_read(code: str, bare: str, at: int) -> bool:
    """True when the sexp text passed at `at` (just after the runner's name) is built from
    literals and run-time pieces the way _SEXP_OP's comment allows; False otherwise (listed)."""
    open_at = bare.find("(", at, at + _LOOK)
    if open_at < 0 or bare[at:open_at].strip():
        return False
    depth, end = 0, open_at
    for end in range(open_at, min(len(bare), open_at + 4 * _LOOK)):   # bounded scan
        depth += {"(": 1, ")": -1}.get(bare[end], 0)
        if depth == 0:
            break
    if depth:
        return False
    argument = code[open_at + 1:end]
    if "eval" in argument.lower():
        return False
    return _name_slots_only(argument)


def _name_slots_only(argument: str) -> bool:
    """True for quoted literals (no escapes) joined by ".." with each run-time piece (a dotted
    name) inside a !...! slot: the number of "!" in the literal text before the piece is odd, so
    it proves the piece is quoted at run time (FSO reads "!" as '"'; J86-1), and even at the end.
    Adjacent literals are joined, so "eval" split across them is still seen (J86-4). The first
    literal must name an operator. Bounded: every step consumes at least two characters."""
    pos, text, pieces = 0, "", 0
    while pos < len(argument):
        piece = _SEXP_PIECE.match(argument, pos)
        if piece:
            text += piece.group(2)
            pos = piece.end()
        else:
            # a dotted name: segments joined by single dots, so ".." is never eaten
            name = re.match(r"\s*[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*", argument[pos:])
            if not name or text.count("!") % 2 == 0:
                return False                   # not a name, or a name outside any slot
            pos, pieces = pos + name.end(), pieces + 1
        if pos < len(argument):
            if not argument.startswith("..", pos):
                return False
            pos += 2
    return (bool(text) and text.count("!") % 2 == 0 and "eval" not in text.lower()
            and bool(_SEXP_OP.match(text)) and not argument.rstrip().endswith(".."))


def _declares(bare: str, m: re.Match) -> bool:
    """True when the loader name at m is being declared (a function, a parameter, an assignment
    target or table key), not used."""
    # pos/endpos, not a slice: the lookbehind must see the character before the window, or a
    # window starting inside register_function( reads as "function (" (H86-1; probed)
    return bool(_DECLARED_BEFORE.search(bare, max(0, m.start() - _LOOK), m.start())
                or _ASSIGNED_AFTER.match(bare, m.end()))


def _loads(code: str, bare: str) -> tuple[list[str], list[str]]:
    """Return (paths, unread) for every load the code names: paths are the literal paths
    loadfile/dofile are given, in order, de-duplicated; unread describes each load whose code
    the check cannot read, with its line (counted as the scan goes, not from the start each
    time: C86-13)."""
    paths: list[str] = []
    unread: list[str] = []
    found = sorted([(m.start(), "loader", m) for m in _LOADER.finditer(bare)]
                   + [(m.start(), "other", m) for m in _OTHER_LOADER.finditer(bare)]
                   + [(m.start(), "sexp", m) for m in _SEXP_RUN.finditer(bare)],
                   key=lambda t: t[0])
    line, pos = 1, 0
    for start, what, m in found:
        line, pos = line + code.count("\n", pos, start), start
        if what == "other":
            unread.append(f"{m.group(0).strip()} at line {line} (a loader by another name)")
            continue
        if what == "sexp":
            text = _literal_arg(code, bare, m.end(), lines=True)
            if text is None and _built_sexp_read(code, bare, m.end()):
                continue
            if text is None or "eval" in text.lower():
                written = "".join(m.group(0).split())     # mn.runSEXP or Mission.runSEXP
                unread.append(f"{written} at line {line} (sexp text that can run Lua "
                              "through script-eval)")
            continue
        name = m.group(1)
        # Only the declaring occurrence is skipped. A local that reuses a loader's name is
        # listed at every use: telling which binding a use refers to needs scope analysis,
        # and the whole-text guess hid real loads (#86 review I86-3/4); the cost is noise
        if _declares(bare, m):
            continue
        path = _literal_arg(code, bare, m.end()) if name in _FILE_LOADERS else None
        if path is not None:
            if path not in paths:
                paths.append(path)
        elif name in _FILE_LOADERS:
            unread.append(f"{name} at line {line} (a path built at run time, or not a call)")
        else:
            unread.append(f"{name} at line {line} (code or module loaded at run time)")
    return paths, unread


def _loaded_paths(code: str, bare: str,
                  is_absolute: Callable[[str], bool] | None = None) -> list[str]:
    """Return the absolute paths the code passes to loadfile/dofile as literals, in order,
    de-duplicated.

    WHY "absolute" is asked of the OS and not "starts with a slash" (found by the first
    Windows run of the tests, 2026-11-17): a Windows path starts with a drive letter, so on
    Windows no loaded file was ever read and every one was reported as unchecked.
    """
    followed = _followed if is_absolute is None else is_absolute
    return [p for p in _loads(code, bare)[0] if followed(p)]


def _read_script(path: str) -> str | None:
    """Return a regular file's text (bounded read), or None when it should not be checked."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _FILE_MAX_BYTES:
            return None                  # FIFOs and devices would block or never end (QA CR-6)
        with open(path, "rb") as f:
            return f.read(_FILE_MAX_BYTES + 1).decode("utf-8", errors="replace")
    except OSError:
        return None                      # a missing file makes loadfile return nil, not a crash


def check(code: str, scripting_json: Path) -> tuple[list[str], list[str]]:
    """Return (problems, unchecked) for `code` and the absolute-path files it loads (one level).

    problems: at most _REPORT_MAX messages plus a count line. unchecked (at most _UNCHECKED_MAX
    plus a count line): loaded paths that were not read (relative, missing, special, oversize,
    or past _FILES_MAX), loads whose code is not a literal file, and what a read file loads.
    """
    api = json.loads(scripting_json.read_text(encoding="utf-8"))
    libs, names = library_members(api), api_names(api)
    bare = strip_comments_and_strings(code)
    texts, unchecked, nested = [(code, bare, "")], [], []
    paths, unread = _loads(code, bare)
    # what the sent code itself loads comes first, so the cap never hides it (G86-6)
    unchecked += [p for p in paths if not _followed(p)]  # relative loads are never followed
    unchecked += unread
    followed = [p for p in paths if _followed(p)]
    for i, path in enumerate(followed):
        text = _read_script(path) if i < _FILES_MAX else None
        if text is None:
            unchecked.append(path)
            continue
        text_bare = strip_comments_and_strings(text)
        texts.append((text, text_bare, f"{path}: "))
        # one level deep: whatever a loaded file loads in turn is listed, never read (C86-1),
        # unless it is a file already read at the first level (G86-3)
        deeper, deeper_unread = _loads(text, text_bare)
        # a file read at the first level was checked, whoever loads it again, itself included
        nested += [f"{path}: {e}" for e in deeper if e not in followed[:_FILES_MAX]]
        nested += [f"{path}: {e}" for e in deeper_unread]
    unchecked += nested
    if len(unchecked) > _UNCHECKED_MAX:
        unchecked = [*unchecked[:_UNCHECKED_MAX], f"... and {len(unchecked) - _UNCHECKED_MAX} more"]
    keys = declared_keys([b for _, b, _ in texts])
    roots = table_roots([b for _, b, _ in texts])
    types = lua_types.Api(api)
    lists = list_names(types, [b for _, b, _ in texts])
    # a table a file keeps to itself (`local Mission = {}`) says nothing of the others' Mission
    bound = [lua_types.set_globally(b) | (own_tables(text, b, libs) - lua_types.bound(b))
             for text, b, _ in texts]
    found = []
    for i, (text, b, prefix) in enumerate(texts):
        nowhere = member_problems(b, names, keys, roots, lists)
        taken = set().union(*bound[:i], *bound[i + 1:])
        kinds = _not_said(lua_types.problems(types, b, taken), nowhere)
        found += [prefix + p for p in problems_in(text, b, libs, taken) + nowhere + kinds]
    if len(found) > _REPORT_MAX:
        found = [*found[:_REPORT_MAX], f"... and {len(found) - _REPORT_MAX} more"]
    return found, unchecked
