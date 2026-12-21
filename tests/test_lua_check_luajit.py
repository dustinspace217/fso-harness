"""The Lua pre-check's load scanner against a Lua that runs (issue #86).

lua_check finds loads with regular expressions, which only guess at Lua's grammar: six review
rounds each found a form the reading before it had missed. This test does not read; it runs.
Every snippet below is executed in LuaJIT with the loaders and the sexp runners replaced by
recorders, and what Lua really passed them is compared with what lua_check._loads says it read or
listed:

  A. every real load is read (its path is among the literal paths) or listed as not checked
     under that loader's name;
  B. every path the check says it read is a string Lua really gave a file loader (so the check
     never reads another file than the one Lua would open);
  C. sexp text that is not listed holds no "eval", and every run-time piece in it sits inside a
     !...! name slot (FSO reads "!" as a quote).

The snippets are a full product of call forms, loaders and path spellings: no randomness. The
controls at the bottom put faults back, one per property, and expect the comparison to report a
named snippet under that property: a comparison that cannot fail proves nothing.

What this comparison is not:
- LuaJIT is not the engine's Lua. FSO builds its bundled Lua 5.1.5 (FSO_USE_LUAJIT is off;
  docs/research/scripting.lua names the version). The corpus keeps to what both read the same
  way: of escapes, only a doubled backslash, an escaped quote and a tab. Where they differ it
  cannot run: Lua 5.1.5 drops the backslash of an escape it does not know (a path written
  C:, backslash, mods is opened as C:mods) and LuaJIT refuses the chunk. lua_check lists such
  a path instead of reading it, which tests/test_lua_check.py pins by hand
  (test_a_quoted_path_is_read_only_when_its_text_is_what_the_engine_opens).
- Property C holds Lua's string building against the scanner's own rule (an odd number of "!"
  before a run-time piece), not against the engine's sexp reader.
- A loader or sexp runner reached through another name for its table (`local g = _G;
  g.dofile(p)`) is neither read nor listed: a known hole, pinned in tests/test_lua_check.py, and
  so not among the forms here.
"""
import functools
import itertools
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from fsoctl import lua_check

LUAJIT = shutil.which("luajit")
pytestmark = pytest.mark.skipif(not LUAJIT, reason="luajit is not installed")

# Path literals as Lua source: plain, both quotes, long brackets, relative, a Windows path with
# doubled backslashes (one backslash each at run time), the other quote inside, an escaped
# quote, a real escape, a long bracket's dropped first newline, a space.
_PATHS = ['"/abs/a.lua"', "'/abs/a.lua'", "[[/abs/a.lua]]", "[==[/abs/a.lua]==]", '"rel.lua"',
          '"C:\\\\mods\\\\x.lua"', '"it\'s.lua"', '"a\\"b.lua"', '"/abs/t\\tab.lua"',
          "[[\n/abs/nl.lua]]", '"/abs/sp ace.lua"']
# Ways a loader {L} appears with a path {P}: calls with and without parentheses, comments in the
# way, concatenations, the loader as a value or an argument, declarations, names in comments
# and strings, and reaches through _G.
_FORMS = ["{L}({P})", "{L} {P}", "{L}{P}", "{L}( {P} )", "{L}(\n  {P}\n)", "{L}({P}) -- c",
          "{L}({P} --[[c]])", "{L}( --[[c]] {P})", "{L}({P}, 't')", "{L}({P} .. s)",
          "{L}(s .. {P})", "x = {L} {P} .. s", "x = s .. {L}({P})", "x = s..{L}({P})",
          "pcall({L}, {P})", "local f = {L}; f({P})", "({L})({P})", "t = {{ {L} = 1 }}",
          "if {L} == nil then x = 1 end", "x = {L}", "{L}(p)", "-- {L}({P})",
          "--[[ {L}({P}) ]]", "y = '{L}(1)'", "my_function({L}({P}))",
          "pcall(function() return {L}({P}) end)", "local function g({L}) return 1 end",
          "t = {{}}; t.{L} = 1", "_G.{L}({P})", "_G['{L}']({P})", "x = ({L}({P}))",
          "{L}({P})({P})", "local {L} = {L}; {L}({P})", "x = {{ {L}({P}) }}", "return {L}({P})"]
_LOADERS = ["dofile", "loadfile", "loadstring", "require", "load"]
_SINGLES = list(itertools.product(_FORMS, _LOADERS, _PATHS))
# Sexp text given to the runners: literal, built with names in and out of !...! slots, with
# "eval" whole, split and in a long string, runners by other names, and as values.
_SEXP = ['mn.runSEXP("( send-message !x! )")', 'mn.runSEXP("( op !" .. name .. "! )")',
         'mn.runSEXP("( op !" .. name .. "! !" .. me.Name .. "! )")',
         'mn.runSEXP("( op " .. name .. " )")', 'mn.runSEXP("( " .. op .. " !x! )")',
         'mn.runSEXP("( op !a!" .. name .. "!b! )")', 'mn.runSEXP("( script-ev" .. "al !x! )")',
         "mn.runSEXP [[( op !x! )]]", 'mn.runSEXP"( op !x! )"', 'mn.runSEXP"( script-eval !x! )"',
         "mn.runSEXP(name)", 'mn.runSEXP(("( op !x! )"))', 'mn.runSEXP("( op !" ..name.. "! )")',
         "Mission.evaluateSEXP('( is-event-true-delay !' .. ev .. '! 0 )')",
         'mn.runSEXP("( when " .. op .. " )")', 'mn.runSEXP("( op !x! )" .. extra)',
         'mn.runSEXP("( op !" .. name .. "!" .. ev .. "! )")',
         'mn.runSEXP("( op !x! " .. "!" .. name .. "! )")',
         'mn.evaluateNumericSEXP("( op !" .. me.Name .. "! )" )',
         'local r = mn.runSEXP; r("( op !" .. name .. "! )")',
         'mn.runSEXP("( op !" .. name .. "! ) " .. [[( script-eval !x! )]])',
         'mn.runSEXP("( op !" .. tostring(name) .. "! )")',
         'mn.runSEXP("( op !" .. name .. "! )" --[[ c ]])',
         '_G.mn.runSEXP("( script-eval !x! )")', 'mn["runSEXP"]("( script-eval !x! )")',
         'mn.runSEXP("( OP !" .. name .. "!" .. " )")', 'mn.runSEXP("( op \'" .. name .. "\' )")',
         'mn.runSEXP("( op !x!" .. " !" .. name .. "! " .. "!" .. ev .. "! )")']

# The Lua side. Each snippet runs in an environment of its own:
#   setmetatable(env, {__index = _G})  a name the snippet reads and env lacks (pcall, tostring)
#                                      falls through to the real globals;
#   env._G = env                       so `_G.dofile` and `_G['dofile']` reach the recorders too;
#   setfenv(fn, env)                   Lua 5.1's way to give a loaded chunk that table as its
#                                      globals (the chunk's own assignments land in it as well).
# The recorders note (name, type of the argument, its text) and return a string, so a call's
# result can be concatenated. A snippet may raise after its calls (calling that string does):
# pcall keeps the driver going, and what was recorded before stands. Run-time names carry \3
# marks, to find them in the built sexp text. Separators: \0 between snippets, \1 between a
# snippet's records, \2 inside a record.
_DRIVER = r'''
local real_ls = loadstring
local out = {}
for i, src in ipairs(S) do
  local calls = {}
  local function rec(name)
    return function(a)
      calls[#calls+1] = name .. "\2" .. type(a) .. "\2" .. tostring(a)
      return "ret"
    end
  end
  local env = setmetatable({}, {__index = _G})
  env._G = env
  for _, n in ipairs({"dofile", "loadfile", "loadstring", "require", "load"}) do env[n] = rec(n) end
  env.mn = {runSEXP = rec("runSEXP"), evaluateSEXP = rec("evaluateSEXP"),
            evaluateNumericSEXP = rec("evaluateNumericSEXP")}
  env.Mission = env.mn
  env.p = "/var/p.lua"; env.s = "S"; env.name = "\3A\3"; env.me = {Name = "\3B\3"}
  env.ev = "\3C\3"; env.op = "script-eval"; env.extra = "( script-eval !x! )"
  env.my_function = function(...) return ... end
  local fn = real_ls(src)
  if not fn then
    out[#out+1] = "SYNTAX"
  else
    setfenv(fn, env)
    pcall(fn)
    out[#out+1] = "RAN\1" .. table.concat(calls, "\1")
  end
end
io.write(table.concat(out, "\0"))
'''


def _snippets() -> list[tuple[str, str]]:
    """Return every (kind, Lua text) pair: each form with each loader and path (_SINGLES, in
    that order), pairs of statements, and the sexp forms. A pair's halves use different loaders
    and different files, so a load dropped from or read into the second half shows (with one
    file for both, the first half's reading covered for it); the `;` keeps Lua from reading a
    second half that starts with a parenthesis as a call on the first."""
    out = [("load", form.format(L=loader, P=path)) for form, loader, path in _SINGLES]
    first = [form.format(L="dofile", P='"/abs/a.lua"') for form in _FORMS[:12]]
    second = [form.format(L="loadfile", P="[==[/abs/b.lua]==]") for form in _FORMS[12:24]]
    out += [("load", a + ";\n" + b) for a, b in itertools.product(first, second)]
    return out + [("sexp", text) for text in _SEXP]


@functools.lru_cache(maxsize=1)
def _lua_results() -> tuple:
    """Run every snippet once in LuaJIT; return, per snippet, None (not valid Lua) or the list
    of (name, type, text) records. Cached: Lua's answers do not depend on lua_check."""
    assert LUAJIT is not None                      # narrowed for the type checker; skipif covers it
    # level-5 long brackets hold any snippet here: none contains "]=====]"
    table = "\n".join(f"S[#S+1] = [=====[{text}]=====]" for _, text in _snippets())
    with tempfile.TemporaryDirectory() as folder:
        script = Path(folder) / "driver.lua"
        script.write_text("local S = {}\n" + table + _DRIVER, encoding="utf-8")
        raw = subprocess.run([LUAJIT, str(script)], capture_output=True, timeout=120,
                             check=True).stdout.decode("utf-8", errors="replace")
    results = []
    for chunk in raw.split("\0"):
        if chunk == "SYNTAX":
            results.append(None)
        else:
            results.append([tuple(rec.split("\2")) for rec in chunk.split("\1")[1:] if rec])
    return tuple(results)


def _in_name_slots(text: str) -> bool:
    """True when every \\3 mark in built sexp text has an odd number of "!" before it."""
    return all(text[:i].count("!") % 2 == 1 for i, ch in enumerate(text) if ch == "\3")


def _not_listed(calls: list, paths: list, unread: list) -> list:
    """Return the real calls that were neither read nor listed (property A). A file load whose
    path is among `paths` was read. Any other call uses up one entry of `unread` that names its
    loader: lua_check writes "dofile at line 1 (...)", "_G.dofile at ..." and, for an index
    into _G, "_G[ at ..."."""
    left, missed = list(unread), []
    for call in calls:
        name, _, value = call
        if name in ("dofile", "loadfile") and value in paths:
            continue
        mine = [e for e in left if e.split(" at line", 1)[0] in (name, "_G." + name, "_G[")]
        if mine:
            left.remove(mine[0])
        else:
            missed.append(call)
    return missed


def _mismatches() -> list[tuple[str, str, str]]:
    """Compare Lua's records with lua_check._loads for every snippet that is valid Lua; return
    (property, snippet, what) for each place a property of the module docstring does not hold."""
    bad = []
    snippets, results = _snippets(), _lua_results()
    assert len(snippets) == len(results)
    for (kind, text), calls in zip(snippets, results, strict=True):
        if calls is None:
            continue
        paths, unread = lua_check._loads(text, lua_check.strip_comments_and_strings(text))
        if kind == "load":
            given = [value for name, type_, value in calls
                     if name in ("dofile", "loadfile") and type_ == "string"]
            missed = _not_listed(calls, paths, unread)
            if missed:
                bad.append(("A", text, f"neither read nor listed: {missed}; listed {unread}"))
            wrong = [p for p in paths if p not in given]
            if wrong:
                bad.append(("B", text, f"read {wrong}, Lua passed {given}"))
        elif not any("SEXP" in entry or "mn[" in entry for entry in unread):
            bad += [("C", text, f"unlisted sexp text {value!r}") for _, type_, value in calls
                    if type_ != "string" or "eval" in value.lower()
                    or not _in_name_slots(value)]
    return bad


def test_every_form_loader_and_path_spelling_runs():
    # a form or a spelling that is never valid Lua tests nothing, and a share of the whole does
    # not show it (review of PR #104: one form and one path never ran, behind a 90% total)
    results = _lua_results()
    ran = [single for single, calls in zip(_SINGLES, results, strict=False) if calls is not None]
    assert {form for form, _, _ in ran} == set(_FORMS)
    assert {loader for _, loader, _ in ran} == set(_LOADERS)
    assert {path for _, _, path in ran} == set(_PATHS)
    assert sum(r is not None for r in results) > 0.85 * len(results)
    assert sum(bool(r) for r in results) > 0.5 * len(results)        # and most record a call
    assert all(r is not None for r in results[-len(_SEXP):])         # every sexp form runs


def test_every_real_load_is_read_or_listed_and_nothing_is_read_wrongly():
    assert _mismatches() == []


def _whole_quoted_text(code: str, bare: str, at: int, lines: bool = False) -> str | None:
    """A reader that takes the first quoted text as the whole argument, whatever follows it."""
    quoted = lua_check._QUOTED.match(code, at)
    return lua_check._path_of(quoted.group(3)) if quoted else None


@pytest.mark.parametrize("name, broken, prop, snippet", [
    # A: "function" inside a name read as a declaration, so the load in it is skipped
    ("_DECLARED_BEFORE", re.compile(r"function\s+$|function\s*[\w.:]*\s*\([^()]*$"),
     "A", 'my_function(dofile("/abs/a.lua"))'),
    # B: a path read from an argument that goes on (Lua passes the joined text)
    ("_literal_arg", _whole_quoted_text, "B", 'dofile("/abs/a.lua" .. s)'),
    # B again, where A cannot see it: a load in a comment read as code (Lua calls nothing)
    ("strip_comments_and_strings", lambda code: code, "B", '-- dofile("/abs/a.lua")'),
    # C: built sexp text accepted whatever follows its first literal
    ("_name_slots_only", lambda argument: argument.lstrip()[:1] in "\"'",
     "C", 'mn.runSEXP("( op " .. name .. " )")'),
])
def test_the_comparison_sees_a_fault_put_back(monkeypatch, name, broken, prop, snippet):
    assert (prop, snippet) not in [(p, text) for p, text, _ in _mismatches()]
    monkeypatch.setattr(lua_check, name, broken)
    assert (prop, snippet) in [(p, text) for p, text, _ in _mismatches()]
