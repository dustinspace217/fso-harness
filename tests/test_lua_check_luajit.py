"""The Lua pre-check's load scanner against a real Lua (issue #86).

lua_check finds loads with regular expressions, which only guess at Lua's grammar: six review
rounds each found a form the reading before it had missed. This test does not read; it runs.
Every snippet below is executed in LuaJIT (the engine's Lua 5.1 grammar) with the loaders and the
sexp runners replaced by recorders, and what Lua really passed them is compared with what
lua_check._loads says it read or listed:

  A. every real load is read (its path is among the literal paths) or listed as not checked;
  B. every path the check says it read is a string Lua really gave a file loader (so the check
     never reads another file than the engine would open);
  C. sexp text that is not listed holds no "eval", and every run-time piece in it sits inside a
     !...! name slot (FSO reads "!" as a quote).

The snippets are a full product of call forms, loaders and path spellings: no randomness. The
controls at the bottom put three bugs of earlier rounds back and expect the comparison to see
each: a comparison that cannot fail proves nothing.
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
# doubled backslashes (one backslash each at run time) and with lone ones (escapes Lua drops),
# the other quote inside, an escaped quote, a real escape, a long bracket's dropped first newline.
_PATHS = ['"/abs/a.lua"', "'/abs/a.lua'", "[[/abs/a.lua]]", "[==[/abs/a.lua]==]", '"rel.lua"',
          '"C:\\\\mods\\\\x.lua"', '"C:\\mods\\x.lua"', '"it\'s.lua"', '"a\\"b.lua"',
          '"/abs/t\\tab.lua"', "[[\n/abs/nl.lua]]", '"/abs/sp ace.lua"']
# Ways a loader {L} appears with a path {P}: calls with and without parentheses, comments in the
# way, concatenations, the loader as a value or an argument, declarations, names in comments
# and strings, and reaches through _G.
_FORMS = ["{L}({P})", "{L} {P}", "{L}{P}", "{L}( {P} )", "{L}(\n  {P}\n)", "{L}({P}) -- c",
          "{L}({P} --[[c]])", "{L}( --[[c]] {P})", "{L}({P}, 't')", "{L}({P} .. s)",
          "{L}(s .. {P})", "{L} {P} .. s", "x = s .. {L}({P})", "x = s..{L}({P})",
          "pcall({L}, {P})", "local f = {L}; f({P})", "({L})({P})", "t = {{ {L} = 1 }}",
          "if {L} == nil then x = 1 end", "x = {L}", "{L}(p)", "-- {L}({P})",
          "--[[ {L}({P}) ]]", "y = '{L}(1)'", "my_function({L}({P}))",
          "pcall(function() return {L}({P}) end)", "local function g({L}) return 1 end",
          "t = {{}}; t.{L} = 1", "_G.{L}({P})", "_G['{L}']({P})", "x = ({L}({P}))",
          "{L}({P})({P})", "local {L} = {L}; {L}({P})", "x = {{ {L}({P}) }}", "return {L}({P})"]
_LOADERS = ["dofile", "loadfile", "loadstring", "require", "load"]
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

# The Lua side. Each snippet runs in its own environment whose loaders and sexp runners record
# (name, type of the argument, its text) and return a string, so a call's result can be
# concatenated or called. Run-time names carry \3 marks, to find them in the built sexp text.
# Separators: \0 between snippets, \1 between a snippet's records, \2 inside a record.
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
    """Return every (kind, Lua text) pair: each form with each loader and path, pairs of
    statements (so offsets and line counts move), and the sexp forms."""
    out = [("load", form.format(L=loader, P=path))
           for form, loader, path in itertools.product(_FORMS, _LOADERS, _PATHS)]
    first = [form.format(L="dofile", P=_PATHS[0]) for form in _FORMS[:12]]
    second = [form.format(L="loadfile", P=_PATHS[2]) for form in _FORMS[12:24]]
    out += [("load", a + "\n" + b) for a, b in itertools.product(first, second)]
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


def _mismatches() -> list[str]:
    """Compare Lua's records with lua_check._loads for every valid snippet; return one line per
    snippet where property A, B or C (module docstring) does not hold."""
    bad = []
    snippets, results = _snippets(), _lua_results()
    assert len(snippets) == len(results)
    for (kind, text), calls in zip(snippets, results, strict=True):
        if calls is None:
            continue
        paths, unread = lua_check._loads(text, lua_check.strip_comments_and_strings(text))
        if kind == "load":
            given = [value for name, kind_, value in calls
                     if name in ("dofile", "loadfile") and kind_ == "string"]
            read_wrongly = [p for p in paths if p not in given]                        # B
            not_read = [c for c in calls
                        if not (c[0] in ("dofile", "loadfile") and c[2] in paths)]
            if read_wrongly or len(not_read) > len(unread):                            # A
                bad.append(f"{text!r}: lua {calls}, read {paths}, listed {unread}")
        elif not any("SEXP" in entry or "mn[" in entry for entry in unread):           # C
            bad += [f"{text!r}: unlisted sexp text {value!r}" for _, kind_, value in calls
                    if kind_ != "string" or "eval" in value.lower()
                    or not _in_name_slots(value)]
    return bad


def test_the_snippets_mostly_run():
    # the product makes some forms that are not Lua ({L}{P} with a quote glued on is fine,
    # "return x; y" is not); most must run, or the comparison below covers little
    results = _lua_results()
    assert sum(r is not None for r in results) > 0.85 * len(results)
    assert sum(bool(r) for r in results) > 0.5 * len(results)        # and most record a call


def test_every_real_load_is_read_or_listed_and_nothing_is_read_wrongly():
    assert _mismatches() == []


def _loose_literal(code: str, bare: str, at: int, lines: bool = False) -> str | None:
    """A reader that takes any quoted text as written (the round-1 fault with escapes)."""
    quoted = lua_check._QUOTED.match(code, at)
    return lua_check._path_of(quoted.group(3)) if quoted else None


@pytest.mark.parametrize("name, broken", [
    # "function" inside a name read as a declaration: my_function(dofile(...)) skipped
    ("_DECLARED_BEFORE", re.compile(r"function\s+$|function\s*[\w.:]*\s*\([^()]*$")),
    # a quoted path read as written although Lua drops a lone backslash
    ("_literal_arg", _loose_literal),
    # built sexp text accepted whatever follows its first literal
    ("_name_slots_only", lambda argument: argument.lstrip()[:1] in "\"'"),
])
def test_the_comparison_sees_a_fault_put_back(monkeypatch, name, broken):
    monkeypatch.setattr(lua_check, name, broken)
    assert _mismatches() != []
