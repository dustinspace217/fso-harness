"""Unit tests for fsoctl/lua_check.py: the pre-send check for agent Lua.

The cases that matter most are the shapes that aborted the engine in the 2026-10-12 demo
(`ba.getControlMode`, `ci:useButtonControl`) and the false-refusal guards (comments, strings,
rebinding, declarations, agent tables, unchecked libraries): a check that refuses good code would
be worse than none. IDs in comments (CR-n, TA-n, MU-n) are the QA findings each test pins.
"""
import json
import ntpath
import os
import posixpath
import time

from pathlib import Path

import pytest

from fsoctl import docs, game, lua_check, lua_types, session
from fsoctl.errors import EXIT_REFUSED, HarnessError

API = {"version": 2, "elements": [
    {"type": "library", "name": "Base", "shortName": "ba",
     "children": [{"name": "print"}, {"name": "getControlInfo"}, {"name": "GameEvents",
                                                                  "shortName": ""}]},
    {"type": "library", "name": "Mission", "shortName": "mn",
     "children": [{"name": "Ships"}, {"name": "getMissionTime"}, {"name": "runSEXP"},
                  {"name": "evaluateSEXP"}, {"name": "evaluateNumericSEXP"}]},
    {"type": "library", "name": "Controls", "shortName": "io", "children": [{"name": "getMouseX"}]},
    {"type": "library", "name": "Options", "shortName": "opt", "children": []},
    {"type": "library", "name": "HookVariables", "shortName": "hv", "children": []},
    {"type": "library", "name": "Sub", "shortName": "", "children": [{"name": "x"}]},
    {"type": "class", "name": "ship", "shortName": "ba", "children": [{"name": "Name"}]},
]}


def _p(code):
    """problems_in for one text.

    WHY library_members runs here and not once at import: mutmut picks the tests for a mutant
    by coverage, and code run while the module is imported is credited to no test, so every
    library_members mutant survived the first mutation pass untested.
    """
    bare = lua_check.strip_comments_and_strings(code)
    return lua_check.problems_in(code, bare, lua_check.library_members(API))


def test_library_members_only_checked_libraries_by_short_and_full_name():
    libs = lua_check.library_members(API)
    assert libs["ba"] == libs["Base"] == {"print", "getControlInfo", "GameEvents"}
    assert set(libs) == {"ba", "Base", "mn", "Mission", "io", "Controls"}   # not opt/hv/"", class


def test_library_members_tolerates_missing_keys():
    assert lua_check.library_members({}) == {}
    assert lua_check.library_members({"elements": [{"type": "library", "name": "Base",
                                                    "shortName": "ba"}]}) == {"ba": set(),
                                                                              "Base": set()}


@pytest.mark.parametrize("code, said", [
    ("ba.nope = 1", "ba.nope"), ("function ba.nope() end", "ba.nope"),
    ("function ba:nope() end", "ba.nope"), ("ba:nope()", "ba.nope"),
    ("ba:helper()", "ba.helper"),                               # a member of mn, not of ba
    ("ba['nope'] = 1", "ba['nope']"), ('ba [ "nope" ] = 1', 'ba [ "nope" ]'),
    ("x = ba['my key']", "ba['my key']"), ("x = ba[1]", "ba[1]"), ("x = ba['']", "ba['']"),
    ("x = 'a'..ba['nope']", "ba['nope']"), ("ba.nope = {}; x = ba.nope", "ba.nope"),
    ("x = Base.nope", "Base.nope"), ("y, ba.nope = 1, 2", "ba.nope"),
    ("Base.GameEvents = 1; x = Base.nope", "Base.nope"),        # a member it has says nothing
    ("Base['GameEvents'] = 1; x = Base.nope", "Base.nope"),
    ("x = Base['nope']", "Base['nope']"), ("x = Base['nope'] == 1", "Base['nope']"),   # reads
    ("x = y -- Base['q']\n= 1; z = Base.nope", "Base.nope"),                          # a comment
    # read in a list, not set by one
    ("local b1, m1 = ba, mn\ny = 1\nba.nope()", "ba.nope"),
    ("f(ba, x) y = 1 ba.nope()", "ba.nope")])
def test_a_name_a_library_lacks_is_refused_in_every_form(code, said):
    # each kind ends the engine (probe-results section 19); until 2026-12-21 the check passed
    # all of these but the plain reads, and its message advised one
    api = {**API, "elements": [*API["elements"], {"type": "library", "name": "Other",
                                                  "children": [{"name": "helper"}]}]}
    bare = lua_check.strip_comments_and_strings(code)
    found = lua_check.problems_in(code, bare, lua_check.library_members(api))
    assert [p.split(": this build")[0] for p in found] == [said]
    assert "None" not in found[0]


@pytest.mark.parametrize("sets", [
    "ba = { nope = 1 }", "ba, n = {}, 0", "n, ba = 0, {}", "_G.ba = {}", "function ba() end",
    "local a, b\nba, n = {}, 0"])
def test_a_library_another_text_of_the_call_replaces_is_not_checked(tmp_path, sets):
    lib = _write(tmp_path / "lib.lua", sets)
    assert lua_check.check(f'dofile("{lib}"); x = ba.nope', _api_file(tmp_path))[0] == []
    _write(tmp_path / "lib.lua", "x = ba.nope")                  # and the other way round
    assert lua_check.check(f'{sets}; dofile("{lib}")', _api_file(tmp_path))[0] == []


@pytest.mark.parametrize("keeps", [
    "local ba = ba", "function pick(ba) end", "for _, ba in pairs(t) do end",
    "for ba = 1, 2 do end", "local n, ba = 1, 2", "local ba, n = 1, 2", "local ba",
    "y, ba.GameEvents = 1, 2", "local function ba() end", "function ba.print() end"])
def test_a_name_another_file_keeps_to_itself_does_not_switch_the_check_off(tmp_path, keeps):
    lib = _write(tmp_path / "lib.lua", keeps)
    found, _ = lua_check.check(f'dofile("{lib}"); ba.nope()', _api_file(tmp_path))
    assert [f.split(":")[0] for f in found] == ["ba.nope"]


def test_a_full_name_one_text_makes_a_table_is_one_for_the_others(tmp_path):
    lib = _write(tmp_path / "lib.lua", "Mission.phase = 2")
    assert lua_check.check(f'dofile("{lib}"); return Mission.phase', _api_file(tmp_path))[0] == []
    _write(tmp_path / "lib.lua", "x = Mission.phase")
    assert len(lua_check.check(f'dofile("{lib}")', _api_file(tmp_path))[0]) == 1


def test_a_table_another_file_keeps_to_itself_does_not_switch_a_full_name_off(tmp_path):
    lib = _write(tmp_path / "lib.lua", "local Mission = {} function Mission.go() end")
    found, _ = lua_check.check(f'dofile("{lib}"); x = Mission.nope', _api_file(tmp_path))
    assert [f.split(":")[0] for f in found] == ["Mission.nope"]


def test_every_file_of_the_call_counts_whatever_its_place(tmp_path):
    # a file that cannot be read ends nothing, a name set in the middle file reaches the first
    # text, and what each file loads is listed
    gone = (tmp_path / "gone.lua").as_posix()
    one = _write(tmp_path / "one.lua", "ba = {}; dofile('/x/a.lua')")
    two = _write(tmp_path / "two.lua", "y = mn.nope; dofile('/x/b.lua')")
    code = "".join(f'dofile("{f}"); ' for f in (gone, one, two)) + "x = ba.nope"
    found, unchecked = lua_check.check(code, _api_file(tmp_path))
    assert [f.split(": this build")[0] for f in found] == [f"{two}: mn.nope"]
    assert unchecked == [gone, f"{one}: /x/a.lua", f"{two}: /x/b.lua"]


def test_what_a_loaded_file_defines_counts_for_the_sent_code(tmp_path):
    lib = _write(tmp_path / "lib.lua", "T = {}; function U:Go() end")
    code = f'dofile("{lib}"); u:Go(); x = T.Elsewhere'
    assert lua_check.check(code, _api_file(tmp_path))[0] == []
    assert len(lua_check.check("u:Go(); x = T.Elsewhere", _api_file(tmp_path))[0]) == 2


def test_known_limits_of_the_library_check():
    # a short name an earlier call replaced works in the engine and is refused; an alias and a
    # key from a variable are fatal and pass
    assert len(_p("ba.x = 1")) == 1
    assert _p("local b = ba; b.nope = 1; x = ba[k]; y = ba[ [[nope]] ]; _G.ba.nope = 1") == []
    # so are a full name an earlier call replaced, when this one only reads it (refused), and a
    # library read in a list that ends in a string (passes)
    assert len(_p("return Mission.phase")) == 1
    assert _p('local b, s = ba, "x"\ny = 1\nba.nope()') == []


# ---- refusals ---------------------------------------------------------------------------------

@pytest.mark.parametrize("code, word", [
    ("local m = ba.getControlMode()", "getControlMode"),          # demo crash 2
    ("x = mn.getMisionTime()", "getMisionTime"),                  # typo
    ("if ba . getControlMode then end", "getControlMode"),        # spaces around the dot
    ('ba.print("mode "..ba.getControlMode())', "getControlMode"), # CR-1: after .. concat
    ("x = Base.getControlMode()", "getControlMode"),              # CR-11: full library name
    ('io.write("hi")', "write"),                                  # CR-8: io is FSO's Controls
    ("cfg.ba = 1; ba.getControlMode()", "getControlMode"),        # TA-8: field assign, no rebind
    ("xba = 1; ba.nope()", "nope"),                               # TA-8: longer name, no rebind
    ('x = "abc\nba.nope()', "nope"),                              # TA-11: short string ends at \n
    ("--[==[ x ]==] ba.nope()", "nope"),                          # TA-10: comment closes at ]==]
    ("--[==[x]==]ba.nope()", "nope"),                             # MU: exact end of the comment
    ("ba.print([==[ x ]==]) ba.nope()", "nope"),                  # TA-10: long string closes
    ("ba.print([[x]])ba.nope()", "nope"),                         # MU: exact end of long string
    ('ba.print("a\\"b")ba.nope()', "nope"),                       # escaped quote then code
    ('x = "\\\\" ba.nope()', "nope"),                              # MU: escaped backslash ends
    ('x = "" ba.nope()', "nope"),                                    # MU: empty string
    ("Xa = 1 ba.nope()", "nope"),                                    # MU: only quotes open strings
    ("t[a[1]] = 1 --[[ x ]] ba.nope()", "nope"),                     # MU: earlier ]] ignored
    ("t[a[1]] = [[x]] ba.nope()", "nope"),                           # MU: same, long string
    ("--[[a]] ba.nope() --[[b]]", "nope"),                           # MU: first close, not last
    ("x = [[a]] ba.nope() y = [[b]]", "nope"),                       # MU: same, long string
    ("ba.print('x') -- note\nba.nope()", "nope"),                 # MU: comment not at offset 0
])
def test_unknown_library_member_is_refused(code, word):
    found = _p(code)
    assert len(found) == 1 and word in found[0] and "take no new names" in found[0]


@pytest.mark.parametrize("call", ["accessButtonInfo", "useButtonControl", "getButtonControlName",
                                  "getButtonControlNumber"])
def test_colon_call_on_no_self_function_is_refused(call):
    found = _p(f'ci:{call}(-1, "SHIELD_EQUALIZE")')
    assert len(found) == 1 and "dot" in found[0]


@pytest.mark.parametrize("code", ['ci : useButtonControl (1)',            # TA-12: spaced
                                  'ci:getButtonControlNumber"X"',         # CR-11: string call
                                  "ci:getButtonControlNumber[[X]]", "ci:accessButtonInfo{}"])
def test_colon_call_forms_are_refused(code):
    assert len(_p(code)) == 1


def test_same_mistake_twice_is_reported_once():
    assert len(_p("ba.nope() ba.nope()")) == 1


# ---- code that must pass --------------------------------------------------------------------

@pytest.mark.parametrize("code", [
    'ci.useButtonControl(-1, "SHIELD_EQUALIZE")',    # the correct form
    "local t = mn.getMissionTime(); ba.print(t)",
    "-- ba.getControlMode() in a comment",
    "x = 1 -- ba.nope() later on the line",
    "--[[ ba.getControlMode()\n ci:useButtonControl(1) ]] ba.print(1)",
    "--[==[ ba.nope ]] still comment ]==] ba.print(1)",
    'ba.print("ba.getControlMode() ci:useButtonControl(")',
    "ba.print('it''s ba.nope')",
    "ba.print([[ ba.nope ]]) ba.print([=[ ]] ba.nope ]=])",
    'ba.print("esc \\" ba.nope")',
    "local ba = {}; ba.anything = 1",                # rebound locally
    "local ba\nif x then ba.anything() end",         # TA-9: bare local declaration
    "local a, ba = 1, {}; ba.anything = 1",          # second name in a local list
    "ba = {}; ba.anything = 1",                      # rebound globally
    "local function f(ba) return ba.anything end",   # parameter
    "for k, ba in pairs(t) do x = ba.anything end",  # loop variable
    "x = ba['print']; ba.GameEvents = 1; ba[\"GameEvents\"] = 1",       # members, by any form
    "x = ba[k]; z = t.ba['nope']; w = t['nope']; v = t.ba[1]",          # not settled, not ba
    "ba, n = {}, 0; ba.anything = 1", "_G.ba = {}; ba.anything = 1", "ba:print()",
    # a full name may be a table an earlier call made
    "Mission.phase = 2; if Mission.phase == 2 then end", "function Mission.go() end Mission.go()",
    "Mission['phase'] = 2; x = Mission['phase']", "Mission[1] = 2; x = Mission[1]",
    # two lists on neighbouring lines are two statements
    "local a, b = nil, nil\nba, n = {}, 0\nba.anything = 1",
    "local a, b\nba, n = {}, 0\nba.anything = 1",
    "for i, s in ipairs(q) do ba, n = s, i end x = ba.anything",
    "-- ba['nope'] in a comment\nx = \"ba['nope']\"",
    "local ba = {}; ba['anything'] = 1",
    "x = f().ba.nope; y = t[1].ba.nope; z = q.ba.nope",   # TA-7: fields of other things
    "x = hv.Player; y = opt.whatever; z = ts.x",     # not checked libraries
    "A1.fly = fly; A1.log = {}",                     # agent tables are never checked
    "s:firePrimary(); ci:getSomething(); ci:useButtonControlX(1)",   # TA-12: other colon calls
    "x = Base.print",                                # full name, real member
    "ci:useButtonControl",                           # a reference, not a call
])
def test_clean_code_passes(code):
    assert _p(code) == []


def test_comparison_is_not_a_rebinding():
    # `ba == x` must not count as `ba = ...`, or every compare would switch the check off.
    assert _p("if ba == nil then end ba.nope()")


def test_strip_keeps_offsets_and_newlines():
    code = 'a = "x\ny"\n-- c\nb = [[\nz]]'
    out = lua_check.strip_comments_and_strings(code)
    assert len(out) == len(code) and out.count("\n") == code.count("\n")
    assert "x" not in out and "z" not in out and "a =" in out and "b =" in out


@pytest.mark.parametrize("code", ['ba.print("open ba.nope', "--[[ open ba.nope",
                                  "ba.print([[ open ba.nope", "ba.print('open\\"])
def test_unterminated_string_and_comment_run_to_the_end(code):
    out = lua_check.strip_comments_and_strings(code)
    assert len(out) == len(code) and "open" not in out
    assert _p(code) == []


# ---- check(): the API file and loaded files ---------------------------------------------------

def _api_file(tmp_path):
    p = tmp_path / "scripting.json"
    p.write_text(json.dumps(API))
    return p


def _write(path, text):
    """Write a script and return its path as Lua source would name it: with forward slashes
    on every OS (a backslash inside a Lua string starts an escape)."""
    path.write_text(text)
    return path.as_posix()


def test_check_follows_loadfile_one_level(tmp_path):
    deeper = _write(tmp_path / "deeper.lua", "ba.deep_nope()")
    inner = _write(tmp_path / "pilot.lua", f'ci:useButtonControl(-1, "X")\nloadfile("{deeper}")')
    found, unchecked = lua_check.check(f'local f = loadfile("{inner}"); f()', _api_file(tmp_path))
    assert len(found) == 1 and str(inner) in found[0]                     # TA-4: not deeper
    # ...but what the loaded file loads is listed, not silently passed (#86 review C86-1)
    assert unchecked == [f"{inner}: {deeper}"]


def test_dofile_is_followed(tmp_path):
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    found, _ = lua_check.check(f'dofile("{bad}")', _api_file(tmp_path))
    assert len(found) == 1 and str(bad) in found[0]                       # TA-5


def test_a_new_name_given_to_a_library_in_a_loaded_file_is_refused_there(tmp_path):
    lib = _write(tmp_path / "lib.lua", "function mn.helper() end")
    found, _ = lua_check.check(f'dofile("{lib}"); mn.helper()', _api_file(tmp_path))
    assert [f.split(":")[0] for f in found if not f.startswith(lib)] == ["mn.helper"]
    assert [f.startswith(f"{lib}: mn.helper") for f in found].count(True) == 1


def test_commented_out_load_is_not_followed(tmp_path):
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    found, unchecked = lua_check.check(f'-- loadfile("{bad}")', _api_file(tmp_path))
    assert found == [] and unchecked == []                                # TA-6 / CR-6


def test_relative_load_is_reported_unchecked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / "rel.lua", "ba.nope()")
    found, unchecked = lua_check.check('dofile("rel.lua")', _api_file(tmp_path))
    assert found == [] and unchecked == ["rel.lua"]                       # TA-3 / CR-7


def test_missing_absolute_load_is_reported_unchecked(tmp_path):
    found, unchecked = lua_check.check('loadfile("/no/such/file.lua")', _api_file(tmp_path))
    assert found == [] and unchecked == ["/no/such/file.lua"]


def test_size_cap_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(lua_check, "_FILE_MAX_BYTES", 4)
    at = _write(tmp_path / "at.lua", "ba.x")                 # exactly 4 bytes, all of them read
    over = _write(tmp_path / "over.lua", "ba.x ")            # 5 bytes: not checked
    found, unchecked = lua_check.check(f'dofile("{at}") dofile("{over}")', _api_file(tmp_path))
    assert len(found) == 1 and unchecked == [str(over)]                   # TA-13


def test_special_file_is_not_read(tmp_path):
    found, unchecked = lua_check.check('loadfile("/dev/zero")', _api_file(tmp_path))
    assert found == [] and unchecked == ["/dev/zero"]                     # CR-6: no hang


def test_non_utf8_file_does_not_raise(tmp_path):
    bad = tmp_path / "bin.lua"
    bad.write_bytes(b"\xff\xfe ba.nope()")
    found, _ = lua_check.check(f'dofile("{bad.as_posix()}")', _api_file(tmp_path))
    assert len(found) == 1                                                # TA-2


def test_repeated_load_is_read_once_and_file_count_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(lua_check, "_FILES_MAX", 2)
    files = [_write(tmp_path / f"f{i}.lua", f"ba.nope{i}()") for i in range(3)]
    code = " ".join(f'dofile("{f}")' for f in [files[0]] * 5 + files)
    found, unchecked = lua_check.check(code, _api_file(tmp_path))
    assert len(found) == 2 and unchecked == [str(files[2])]               # CR-6


def test_report_is_bounded(tmp_path):
    code = " ".join(f"ba.nope{i}()" for i in range(30))
    found, _ = lua_check.check(code, _api_file(tmp_path))
    assert len(found) == lua_check._REPORT_MAX + 1 and found[-1] == "... and 20 more"   # CR-9


# ---- the verb: refuse before sending, skip (and say why) otherwise --------------------------

@pytest.fixture
def evalsess(tmp_runtime, monkeypatch):
    """A running game session with eval allowed; the bridge call is replaced by a recorder."""
    s = session.new_session(kind="game", binary="/bin/true", fs2path="/tmp", mods=[],
                            mission=None, renderer="opengl", width=1, height=1, switches={},
                            allow_eval=True, extra_args=[])
    monkeypatch.setattr(game.launcher, "require_running", lambda sid: s)
    monkeypatch.setattr(game.launcher, "alive", lambda sess: True)
    sent = []
    monkeypatch.setattr(game, "call", lambda sid, cmd, args=None, timeout=10.0:
                        sent.append((cmd, args)) or {"value": "ok"})
    return s, sent


@pytest.fixture
def with_cache(tmp_path, monkeypatch):
    _api_file(tmp_path)
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: tmp_path)
    return tmp_path


def test_verb_refuses_before_sending(evalsess, with_cache):
    s, sent = evalsess
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, "return ba.getControlMode()")
    assert e.value.code == EXIT_REFUSED and "getControlMode" in e.value.message
    assert "scripting.json" in e.value.hint and sent == []                # TA-14 / CR-10


def test_verb_refuses_for_a_loaded_file(evalsess, with_cache):
    s, sent = evalsess
    bad = _write(with_cache / "ctl.lua", 'ci:useButtonControl(-1, "X")')
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, f'local f = loadfile("{bad}"); f()')
    assert str(bad) in e.value.message and sent == []                     # TA-14


def test_verb_passes_clean_code_and_reports_it(evalsess, with_cache):
    s, sent = evalsess
    reply = game.lua(s.id, "return mn.getMissionTime()")
    assert reply["lua_check"] == "passed"
    assert sent == [("lua", {"code": "return mn.getMissionTime()"})]


def test_verb_reports_files_it_could_not_check(evalsess, with_cache):
    s, sent = evalsess
    reply = game.lua(s.id, 'local f = loadfile("/no/such.lua")')
    assert reply["lua_check"] == "passed (not checked: /no/such.lua)" and len(sent) == 1   # CR-7


def test_require_checked_refuses_code_with_a_load_it_could_not_read(evalsess, with_cache):
    # issue #86: an opt-in for agents that want "checked" to mean all of it
    s, sent = evalsess
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, "local f = loadfile(p)", require_checked=True)
    assert e.value.code == EXIT_REFUSED and "loadfile at line 1" in e.value.message
    assert sent == []
    assert game.lua(s.id, "return mn.getMissionTime()", require_checked=True)["lua_check"] == \
        "passed"
    assert len(sent) == 1


def test_a_sibling_already_read_is_not_listed_again_and_own_loads_come_first(tmp_path):
    # G86-3: u.lua is read at the first level, so p.lua loading it lists nothing; G86-6: the
    # sent code's own unread loads come before what read files load
    u = _write(tmp_path / "u.lua", "x = 1")
    p = _write(tmp_path / "p.lua", f'dofile("{u}")\nrequire "deep"')
    _, unchecked = lua_check.check(f'dofile("{u}"); dofile("{p}")\nrequire "top"',
                                   _api_file(tmp_path))
    assert unchecked == ["require at line 2 (code or module loaded at run time)",
                         f"{p}: require at line 2 (code or module loaded at run time)"]
    me = _write(tmp_path / "me.lua", "")
    me_text = f'dofile("{me}")'
    Path(me).write_text(me_text, encoding="utf-8")         # loads itself: it was read (H86-5)
    assert lua_check.check(me_text, _api_file(tmp_path))[1] == []


def test_a_loaded_files_own_loads_are_listed_and_the_list_is_capped(tmp_path):
    # C86-1: one level deep is read; what that file loads is listed, so require_checked refuses
    deeper = _write(tmp_path / "deeper.lua", "ba.nope()")
    main = _write(tmp_path / "main.lua", f'dofile("{deeper}")\nrequire "m"')
    found, unchecked = lua_check.check(f'dofile("{main}")', _api_file(tmp_path))
    assert found == [] and unchecked == [f"{main}: {deeper}", f"{main}: require at line 2 "
                                         "(code or module loaded at run time)"]
    # C86-13: the list is capped like the problems are
    _, unchecked = lua_check.check("\n".join(f"require 'm{n}'" for n in range(25)),
                                   _api_file(tmp_path))
    assert len(unchecked) == 21 and unchecked[-1] == "... and 5 more"
    _, unchecked = lua_check.check("\n".join(f"require 'm{n}'" for n in range(20)),
                                   _api_file(tmp_path))
    assert len(unchecked) == 20 and "more" not in unchecked[-1]       # exactly at the cap
    assert unchecked[19].startswith("require at line 20")


def test_require_checked_passes_a_check_against_the_engine_as_launched(evalsess, with_cache,
                                                                       monkeypatch):
    # C86-7 e: "passed (against the engine as launched ...)" is a pass
    s, sent = evalsess
    s.switches["engine_hash"] = "abc"
    monkeypatch.setattr(game.launcher, "runs_launched_file", lambda sess: True)
    monkeypatch.setattr(game.launcher, "engine_file_changed", lambda sess: True)
    reply = game.lua(s.id, "return mn.getMissionTime()", require_checked=True)
    assert reply["lua_check"].startswith("passed (against the engine as launched")
    assert len(sent) == 1


def test_require_checked_refuses_when_the_check_could_not_run(evalsess, monkeypatch):
    s, sent = evalsess
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: None)
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, "return 1", require_checked=True)
    assert "no api_docs cache" in e.value.message and sent == []
    assert "run api_docs" in e.value.hint                 # G86-4: not a sandbox, so it helps
    s.network = "sandbox"
    monkeypatch.setattr(game, "_require_game", lambda sid: s)
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, "return 1", require_checked=True)
    assert "api_docs" not in e.value.hint and sent == []  # C86-4: never for a sandbox


def test_verb_without_cache_sends_and_says_skipped(evalsess, monkeypatch):
    s, sent = evalsess
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: None)
    reply = game.lua(s.id, "return ba.getControlMode()")
    assert reply["lua_check"] == "skipped: no api_docs cache for this build" and len(sent) == 1


def test_verb_never_points_a_sandbox_session_at_api_docs(evalsess, monkeypatch):
    # Issue #49: "no api_docs cache" read as advice to run api_docs, which starts the untrusted
    # build outside the sandbox.
    s, sent = evalsess
    s.network = "sandbox"
    monkeypatch.setattr(game, "_require_game", lambda sid: s)
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: None)
    assert game.lua(s.id, "return 1")["lua_check"] == (
        "skipped: no API reference for this build (api_docs would run it outside the sandbox)")
    assert len(sent) == 1


def test_a_reference_that_exists_is_used_in_a_sandbox_session_too(evalsess, with_cache,
                                                                  monkeypatch):
    s, _ = evalsess
    s.network = "sandbox"
    monkeypatch.setattr(game, "_require_game", lambda sid: s)
    assert game.lua(s.id, "return mn.getMissionTime()")["lua_check"] == "passed"


def test_verb_reads_the_session_s_own_game_folder_not_today_s_fs2path(evalsess, monkeypatch):
    # issue #51: the check's reference comes from the session's fs2path, so an FS2PATH changed or
    # unset since the launch neither breaks nor redirects it.
    s, sent = evalsess
    monkeypatch.delenv("FS2PATH", raising=False)
    asked = []
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: asked.append(fs2))
    reply = game.lua(s.id, "return 1")
    assert asked == [Path(s.fs2path)] and len(sent) == 1
    assert reply["lua_check"] == "skipped: no api_docs cache for this build"


def test_verb_skips_the_check_when_the_engine_file_changed(evalsess, with_cache, monkeypatch):
    # issue #51: a rebuilt file's API is not the running engine's; the check says so and does
    # not pass code on the new file's say-so.
    s, sent = evalsess
    monkeypatch.setattr(game.launcher, "engine_file_changed", lambda sess: True)
    reply = game.lua(s.id, "return mn.NoSuchFunction()")
    assert reply["lua_check"].startswith("skipped: the engine file changed") and len(sent) == 1


def test_a_rebuilt_engine_is_checked_against_the_reference_it_launched_with(evalsess, tmp_path,
                                                                            monkeypatch):
    # issue #51 QA CR-1: the launch's hash names the running engine's reference, so the check
    # keeps working after the file at the path is rebuilt.
    s, sent = evalsess
    s.switches = {"engine_hash": "abc123def456"}
    _api_file(tmp_path)
    asked = []
    monkeypatch.setattr(docs, "cached_reference", lambda binary, mods, fs2=None,
                        engine_hash=None: asked.append(engine_hash) or tmp_path)
    monkeypatch.setattr(game.launcher, "engine_file_changed", lambda sess: True)
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, "return ba.nope()")
    assert e.value.code == EXIT_REFUSED and asked == ["abc123def456"] and sent == []
    reply = game.lua(s.id, "return 1")
    assert reply["lua_check"].startswith("passed (against the engine as launched")


def test_a_rebuilt_engine_without_its_reference_says_to_launch_again(evalsess, monkeypatch):
    # QA CR-5: api_docs would make the new file's reference, not this session's
    s, sent = evalsess
    s.switches = {"engine_hash": "abc123def456"}
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: None)
    monkeypatch.setattr(game.launcher, "engine_file_changed", lambda sess: True)
    reply = game.lua(s.id, "return 1")
    assert "launch again" in reply["lua_check"] and len(sent) == 1


def test_a_sandbox_session_whose_file_changed_still_names_no_api_docs(evalsess, monkeypatch):
    # QA TA-6: the sandbox wording wins over the changed-file wording
    s, _sent = evalsess
    s.network = "sandbox"
    monkeypatch.setattr(game, "_require_game", lambda sid: s)
    monkeypatch.setattr(docs, "cached_reference",
                        lambda binary, mods, fs2=None, engine_hash=None: None)
    monkeypatch.setattr(game.launcher, "engine_file_changed", lambda sess: True)
    reply = game.lua(s.id, "return 1")
    assert "outside the sandbox" in reply["lua_check"] and "api_docs" in reply["lua_check"]


@pytest.mark.parametrize("exc", [OSError("binary being rebuilt"), ValueError("bad json")])
def test_verb_check_failure_sends_and_says_why(evalsess, with_cache, monkeypatch, exc):
    s, sent = evalsess
    monkeypatch.setattr(lua_check, "check", lambda *a: (_ for _ in ()).throw(exc))
    reply = game.lua(s.id, "return 1")
    assert reply["lua_check"] == f"skipped: check error: {exc}" and len(sent) == 1   # CR-3


# ---- docs.cached_reference ----------------------------------------------------------------

def _cache_env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(docs.paths, "fs2path", lambda: tmp_path)
    monkeypatch.setattr(docs, "_generate", lambda *a: pytest.fail("must not generate"))
    exe = _write(tmp_path / "engine", "x")
    return str(exe)


def _fill(dest, sizes_off=0):
    dest.mkdir(parents=True)
    sizes = {}
    for name in docs.FILES:
        (dest / name).write_text(name)
        sizes[name] = len(name) + sizes_off
    (dest / docs.MANIFEST).write_text(json.dumps({"files": sizes}))


def test_cached_reference_returns_a_valid_cache(tmp_path, monkeypatch):
    exe = _cache_env(tmp_path, monkeypatch)
    dest = docs.cache_dir(exe, [])
    _fill(dest)
    assert docs.cached_reference(exe, []) == dest                         # TA-1


def test_the_cache_is_found_by_the_session_s_folder_and_launch_hash(tmp_path, monkeypatch):
    # issue #51 QA TA-1: the real lookup, not a stub; today's FS2PATH is somewhere else.
    exe = _cache_env(tmp_path, monkeypatch)
    own = tmp_path / "own-fs2"
    own.mkdir()
    dest = docs.cache_dir(exe, [], own, "abc123def456")
    assert dest.name.startswith("abc123def456-")
    _fill(dest)
    assert docs.cached_reference(exe, [], own, "abc123def456") == dest
    assert docs.cached_reference(exe, [], None, "abc123def456") != dest, "today's folder differs"
    assert docs.cached_reference(exe, [], own) != dest, "the file's own hash differs"


def test_cached_reference_rejects_a_damaged_cache_and_never_generates(tmp_path, monkeypatch):
    exe = _cache_env(tmp_path, monkeypatch)
    assert docs.cached_reference(exe, []) is None
    _fill(docs.cache_dir(exe, []), sizes_off=1)
    assert docs.cached_reference(exe, []) is None
    assert not os.path.exists(tmp_path / "cache" / "fso-harness" / "docs" / "lock")


def test_messages_for_the_code_itself_have_no_file_prefix(tmp_path):
    found, _ = lua_check.check("ba.nope()", _api_file(tmp_path))
    assert found == ["ba.nope: this build's 'ba' library has no 'nope'"
                     ", and libraries take no new names (keep your own in a table of yours)"]


def test_report_at_exactly_the_cap_has_no_count_line(tmp_path):
    code = " ".join(f"ba.nope{i}()" for i in range(lua_check._REPORT_MAX))
    found, _ = lua_check.check(code, _api_file(tmp_path))
    assert len(found) == lua_check._REPORT_MAX and "more" not in found[-1]  # MU check_47


# ---- check 3: member names that exist nowhere ------------------------------------------------

API_M = {"version": 2, "elements": [
    {"type": "library", "name": "Base", "shortName": "ba", "children": [{"name": "print"}]},
    {"type": "class", "name": "ship", "children": [
        {"name": "Name"}, {"name": "HitpointsLeft"}, {"name": "getSignature"}, {"name": "isValid"},
        {"name": "Stats"}, {"name": "PrimaryBanks"}]},
    {"type": "class", "name": "player_stats", "children": [{"name": "MissionPrimaryFriendlyHit"}]},
    {"type": "class", "name": "weaponbanktype", "children": [{"name": "Linked"}]},
]}


def _m(code):
    """member_problems for one text, with that text's own keys and table roots."""
    bare = lua_check.strip_comments_and_strings(code)
    return lua_check.member_problems(bare, lua_check.api_names(API_M),
                                     lua_check.declared_keys([bare]),
                                     lua_check.table_roots([bare]))


def _lib(name, *children, short=""):
    return {"type": "library", "name": name, "shortName": short, "children": list(children)}


def _index(*kinds):
    kind = kinds[0] if len(kinds) == 1 else {"type": "alternative", "elements": list(kinds)}
    return {"type": "function", "name": "__indexer", "returnType": "event", "children": [],
            "parameters": [[{"name": "Index", "type": kind}]]}


# ui.MultiGeneral.NetPlayers and ba.GameEvents as in scripting.json: a sub-library's shortName
# is empty, and a list is a library with an __indexer
API_N = {"version": 2, "elements": [
    {"type": "class", "name": "event", "children": [
        {"type": "property", "name": "Name", "returnType": "string", "children": []}]},
    {"type": "class", "name": "wing", "children": [
        {"type": "property", "name": "Position", "returnType": "vector", "children": []}]},
    _lib("UserInterface", _lib("MultiGeneral", _lib("NetPlayers", _index("number")),
                               _lib("ByName", _index("number", "string")),
                               {"type": "property", "name": "StatusText", "children": []},
                               {"type": "function", "name": "getNetGame"}), short="ui"),
    _lib("Base", _lib("GameEvents", _index("number", "string")), short="ba"),
    _lib("Mission", _lib("Ships", _index("number", "string")), _lib("Weapons", _index("number")),
         short="mn")]}


@pytest.fixture
def nested(tmp_path):
    (tmp_path / "scripting.json").write_text(json.dumps(API_N), encoding="utf-8")
    return lambda code: lua_check.check(code, tmp_path / "scripting.json")


def test_every_level_of_the_reference_is_read():
    # Read two levels deep, 40 capitalised names of a 26.3 build were refused though they work.
    assert lua_check.api_names(API_N) == {
        "event", "Name", "wing", "Position",
        "UserInterface", "ui", "MultiGeneral", "NetPlayers", "ByName", "StatusText",
        "getNetGame", "Base",
        "ba", "GameEvents", "Mission", "mn", "Ships", "Weapons", "__indexer"}
    assert lua_check.list_names(lua_types.Api(API_N), []) == {".GameEvents", ".Ships", ".ByName"}


@pytest.mark.parametrize("code", [
    "local p = ui.MultiGeneral.NetPlayers[1] local t = ui.MultiGeneral.StatusText",
    "local g = ui.MultiGeneral:getNetGame()",
    "f(ba.GameEvents.GS_EVENT_QUIT_GAME)",
    "local s = mn.Ships.Alpha", "local s = mn . Ships . Alpha",
    "local e = ba.GameEvents return e.GS_EVENT_QUIT_GAME",
    "local e; e = ba.GameEvents return e.GS_EVENT_QUIT_GAME",
    "local e = ba.GameEvents or f() return e.GS_EVENT_QUIT_GAME",
    "local Ships = mn.Ships return Ships.Alpha",
    'local e = ba.GameEvents return "x" .. e.GS_EVENT_QUIT_GAME.Name',     # `..` is no member's dot
    "return ba.GameEvents.GS_EVENT_QUIT_GAME.Name",
    "local g = mn.Ships.Alpha return g.Name"])
def test_working_code_on_nested_libraries_and_lists_passes(nested, code):
    # x.Name is x["Name"]: run in the engine on ships, classes, goals and events (2026-12-21)
    assert nested(code) == ([], [])


@pytest.mark.parametrize("code, word", [
    ("local b = ui.MultiGeneral.Bogus", ".Bogus"), ("ui.MultiGeneral:bogus()", ":bogus()"),
    ("local x = hv.Anything local b = ui.MultiGeneral.Bogus", ".Bogus"),   # goes on after hv
    ("local w = mn.Weapons.Alpha", ".Alpha"),                    # that list takes numbers only
    ("local s = mn.Ships[1].Bogus", ".Bogus"),                   # a ship, not the list
    ("local e = ba.GameEvents[1] return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents e = f() return e.Bogus", ".Bogus"),       # set to a list, not only
    ("local e = f() e = ba.GameEvents return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents local e = ba.GameEvents[1] return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents e = ui.MultiGeneral.StatusText return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents local e = ui.MultiGeneral return e.Bogus", ".Bogus"),
    ("local a, e = ba.GameEvents, f() return e.Bogus", ".Bogus"),       # whose value is whose?
    # given a value in another way too: a list assignment, a loop, a parameter, a function, `and`
    ("local e = ba.GameEvents e, x = f(), 1 return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents for _, e in ipairs(t) do g(e.Bogus) end", ".Bogus"),
    ("local e = ba.GameEvents function h(e) return e.Bogus end", ".Bogus"),
    ("local e = ba.GameEvents function e() end return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents and ba.GameEvents[1] return e.Bogus", ".Bogus"),
    ("local e = ba.GameEvents == 1 return e.Bogus", ".Bogus"),
    ("e = ba.GameEvents _G.e = f() return e.Bogus", ".Bogus"),
    # a variable that only has a list's name, and a field that only has the variable's
    ("local Ships = mn.Ships[1] return Ships.Bogus", ".Bogus"),
    ("for _, Ships in ipairs(t) do g(Ships.Bogus) end", ".Bogus"),
    ("function h(Ships) return Ships.Bogus end", ".Bogus"),
    ("Ships = f() return Ships.Bogus", ".Bogus"),
    ("local e = ba.GameEvents return cfg.e.Bogus", ".Bogus"),
    # a member of another class on what the list gives, by a dot as in brackets
    ("return ba.GameEvents.Fine.Position", ".Position"),
    ('return ba.GameEvents["Fine"].Position', ".Position"),
    ("local g = mn.Ships.Alpha return g.Position", ".Position"),
    ("return ba.GameEvents.Fine.Bogus", ".Bogus")])
def test_a_wrong_name_beside_a_list_is_still_refused(nested, code, word):
    found, _ = nested(code)
    assert len(found) == 1 and found[0].startswith(word), found


def test_the_message_offers_no_brackets_for_the_name_it_refused(nested):
    # x["Misspelt"] aborts the engine as x.Misspelt does, and this check does not see it
    (found,), _ = nested("return me.StatusTxt")
    assert '["StatusTxt"]' not in found and "do not make a misspelt member safe" in found


def test_a_list_variable_set_in_a_loaded_file_is_known(nested, tmp_path):
    (tmp_path / "a.lua").write_text("Events = ba.GameEvents", encoding="utf-8")
    code = f'dofile("{(tmp_path / "a.lua").as_posix()}") return Events.GS_EVENT_QUIT_GAME'
    assert nested(code) == ([], [])


def test_a_big_file_with_many_unknown_names_is_checked_in_one_pass(nested):
    # it searched the whole text once for each use of an unknown name (QA WP-4)
    code = "local e = ba.GameEvents\n" + "x = Other.Field\ny = e.GS_EVENT\n" * 20000
    start = time.monotonic()
    found, _ = nested(code)
    assert len(found) == 1 and time.monotonic() - start < 10


@pytest.mark.parametrize("code, word", [
    ("local h = me.Stats.MissionPrimaryFriendlyHits", ".MissionPrimaryFriendlyHits"),  # crash 1
    ("if me:isWarpingOut() then end", ":isWarpingOut()"),       # the 2026-10-15 Lua error
    ("x = f(me).Bogus", ".Bogus"),                               # after a call
    ("x = t[1].Bogus", ".Bogus"),                                # after an index
    ("me:bogus{}", ":bogus()"),                                  # table call form
])
def test_member_that_exists_nowhere_is_refused(code, word):
    found = _m(code)
    assert len(found) == 1 and found[0].startswith(word), found


@pytest.mark.parametrize("code", [
    "local a = me.HitpointsLeft .. me.Name .. tostring(me:getSignature())",   # real members
    "if hv.Beam ~= nil or hv.Weapon then end",                  # hook variables are dynamic
    "A1 = A1 or {}; A1.cfg = A1.cfg or {}; local k = A1.cfg.Kp or 17",       # code's own table
    "local t = {}; local v = t.Anything",                       # local table
    "cfg.KD = 0.3; local k = other.KD",                         # key the code defines
    "local c = { Bar = 2 }; local v = x.Bar",                   # table-constructor key
    "local s = name:lower():sub(1, 3)",                         # Lua string methods
    "local s = \"a\" .. Name",                                  # concatenation, not a field
    "-- me.Bogus and me:bogus() in a comment",                  # comment
    "local s = 'me.Bogus'",                                     # string
    "function obj:helper() end; obj:helper()",                  # method the code defines
    "local n = 1.5 + me.HitpointsLeft",                         # numbers
])
def test_member_check_passes_good_code(code):
    assert _m(code) == []


def test_a_handle_the_text_does_not_settle_still_passes():
    # The documented limit: Linked exists (on weaponbanktype), so reading it on one weaponbank,
    # which aborted the engine on 2026-10-15, passes when nothing says what `me` is
    # (tests/test_lua_types.py has the cases it is refused in). Pinned so the docs stay honest.
    assert _m("local l = me.PrimaryBanks[1].Linked") == []


def test_check_runs_the_member_check_on_code_and_loaded_files(tmp_path):
    api = tmp_path / "scripting.json"
    api.write_text(json.dumps(API_M))
    lib = _write(tmp_path / "lib.lua", "return me.Bogus")
    found, _ = lua_check.check(f'local f = loadfile("{lib}"); return me:nope()', api)
    # each problem in the loaded file starts with that file's path; cut the rest off
    assert sorted(lib if p.startswith(lib) else p[:6] for p in found) == sorted(
        [lib, ":nope("])


def test_no_self_function_colon_call_is_reported_once(tmp_path):
    # Check 2 owns the colon misuse of useButtonControl; check 3 must not add a second message
    # even when the API listing in use lacks the name.
    found, _ = lua_check.check('ci:useButtonControl(-1, "X")', _api_file(tmp_path))
    assert len(found) == 1 and "takes no self" in found[0]


def test_string_call_form_is_a_known_gap():
    # Limit: string literals are blanked before matching, so me:bogus"x" is not seen.
    assert _m('me:bogus"x"') == []


def test_every_link_of_a_chain_is_checked():
    # The first version consumed the owner name, so the link after a checked one was skipped.
    assert len(_m("x = me.Stats.Bogus")) == 1
    assert len(_m("x = me . Stats . Bogus")) == 1


def test_chain_root_stops_at_a_keyword():
    # `if hv.Weapon` must give the root hv (dynamic), not if.
    assert _m("if hv.Weapon ~= nil then end") == []
    assert lua_check._chain_root("if hv.Weapon", len("if hv")) == "hv"
    assert lua_check._chain_root("a.b . c.D", len("a.b . c")) == "a"


def test_a_windows_path_in_a_load_is_absolute_and_is_followed():
    # Found by the first Windows run of this file (2026-11-17): only paths starting with "/"
    # counted as absolute, so on Windows no loaded file was ever checked. In Lua source a
    # backslash is written twice; the path the engine opens has one.
    code = ('dofile("C:/mods/pilot.lua")\n'
            'loadfile("D:\\\\x\\\\lib.lua")\n'
            'dofile("rel.lua") dofile("C:/mods/pilot.lua")')
    bare = lua_check.strip_comments_and_strings(code)
    assert lua_check._loaded_paths(code, bare, ntpath.isabs) == [
        "C:/mods/pilot.lua", "D:\\x\\lib.lua"]
    assert lua_check._loaded_paths(code, bare, posixpath.isabs) == []
    assert lua_check._loaded_paths('dofile("/abs/a.lua")', 'dofile(            )',
                                   posixpath.isabs) == ["/abs/a.lua"]


def test_relative_loads_are_listed_by_the_same_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(lua_check, "_is_absolute", ntpath.isabs)
    _, unchecked = lua_check.check('dofile("C:/no/such.lua") dofile("rel.lua")',
                                   _api_file(tmp_path))
    # each named once; the sent code's own unread loads first (G86-6), then files not read
    assert unchecked == ["rel.lua", "C:/no/such.lua"]


@pytest.mark.parametrize("form", ["dofile([[{p}]])", "dofile [=[{p}]=]", 'dofile "{p}"',
                                  "dofile '{p}'", 'loadfile ( "{p}" )', "dofile[[\n{p}]]",
                                  'local f = loadfile("{p}", "t")',
                                  # C86-7 a: code after a call without parentheses
                                  'dofile "{p}"; x = 1', "dofile [[{p}]]; x = 1",
                                  # C86-2: right after "..", the concatenation operator
                                  'x = "a"..dofile("{p}")',
                                  # G86-1: "function" inside a name is not a declaration
                                  'my_function(dofile("{p}"))',
                                  'functionTable.insert(dofile("{p}"))'])
def test_every_literal_load_form_is_read(tmp_path, form):
    # issue #86: a long-bracket string and a call without parentheses were neither read nor
    # listed (found 2026-11-17: a live check on Windows used [[...]] and the engine died of the
    # loaded file's bad name)
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    found, unchecked = lua_check.check(form.format(p=bad), _api_file(tmp_path))
    assert len(found) == 1 and str(bad) in found[0] and unchecked == [], form


@pytest.mark.parametrize("code, listed", [
    ('local p = "{p}"; dofile(p)', "dofile at line 1"),
    ('dofile("{p}" .. ".bak")', "dofile at line 1"),
    ("dofile(dir .. '/x.lua')", "dofile at line 1"),
    ("x = 1\nlocal f = dofile\nf('{p}')", "dofile at line 2"),
    ("x = 1\nlocal g = loadstring(src)", "loadstring at line 2"),
    ("load(function() return nil end)", "load at line 1"),
    ('require "mymod"', "require at line 1"),
    ("dofile([[{p}]] .. x)", "dofile at line 1"),                    # C86-7 b
    ('s = "v="..require"m"', "require at line 1"),                   # C86-2
    ("_G.dofile(p)", "_G.dofile at line 1"),                         # C86-11
    ('_G["dofile"](p)', "_G[ at line 1"),
    ("local r = rawget(_G, 'x')", "rawget(_G at line 1"),
    ("package.loadlib(p, 'f')", "package.loadlib at line 1"),
    ('mn.runSEXP("( script-eval \'x\' )")', "mn.runSEXP at line 1"),  # C86-5
    ("mn.evaluateSEXP(s)", "mn.evaluateSEXP at line 1"),
    # G86-1: a loader inside an anonymous function's body is a use
    ("pcall(function() return dofile(p) end)", "dofile at line 1"),
    ("run_function(load(s))", "load at line 1"),
    ("if load == nil then x = 1 end", "load at line 1"),   # the loader read as a value
    # G86-2: the string-call forms, the library's long name, after ".."
    ('mn.runSEXP"( script-eval \'x\' )"', "mn.runSEXP at line 1"),
    ("mn.evaluateSEXP[[( script-eval 'x' )]]", "mn.evaluateSEXP at line 1"),
    ('Mission.runSEXP("( script-eval \'x\' )")', "Mission.runSEXP at line 1"),
    ('s = "r="..mn.evaluateNumericSEXP("( script-eval-num \'x\' )")',
     "mn.evaluateNumericSEXP at line 1"),
    ("local r = mn.runSEXP", "mn.runSEXP at line 1"),
    ('mn.runSEXP("( SCRIPT-EVAL \'x\' )")', "mn.runSEXP at line 1"),     # case ignored
    ("getfenv(1).dofile(p)", "getfenv at line 1"),
    ("package.loaders[2]('m')", "package.loaders at line 1"),
    ('x = "a"..loadstring(s)()', "loadstring at line 1"),
    ('dofile("{p}"', "dofile at line 1"),                       # G86-9: unclosed call
    ('_G.mn.runSEXP("( script-eval \'x\' )")', "_G.mn.runSEXP at line 1"),     # H86-2
    ('mn["runSEXP"]("( script-eval \'x\' )")', "mn[ at line 1"),
    ("package.loaded._G.dofile(p)", "package.loaded at line 1"),             # H86-3
    ("local r = debug.getregistry()", "debug.getregistry at line 1"),
    ('mn . runSEXP("( script-eval \'x\' )")', "mn.runSEXP at line 1"),     # MU-c: spaced
])
def test_every_other_load_is_listed_as_not_checked(tmp_path, code, listed):
    # issue #86: a path built at run time, code from loadstring/load and modules from require
    # are named with their line, so "passed" never covers code the check did not read
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    found, unchecked = lua_check.check(code.format(p=bad), _api_file(tmp_path))
    assert found == [] and len(unchecked) == 1 and unchecked[0].startswith(listed), unchecked


@pytest.mark.parametrize("code", [
    '-- dofile(x)\nlocal s = "require x"\nlocal t = {}\nt.load = 1\nt.require = 2',
    "local cfg = { load = 5, require = 2 }",                      # C86-3: table keys
    "local function load(p) return p end",                        # a function's own name
    "function require(m) end",
    "local function f(require, load) return 1 end",               # parameters
    "local load = 5",
    "x = loaded or requirement or loadout",                       # C86-7 d: longer names
    "t.load(1); t.dofile = nil",                                  # C86-7 c: fields
    'mn.runSEXP("( send-message \'x\' )")',                        # sexp without eval
    'local x = 1; mn.evaluateSEXP([[( true )]])',
    'mn.runSEXP "( send-message \'x\' )"',                         # G86-2, no parentheses
    "mn.evaluateSEXP([[\n( true )\n]])",                          # G86-5: sexp over lines
])
def test_what_is_not_a_load_is_not_listed(tmp_path, code):
    found, unchecked = lua_check.check(code, _api_file(tmp_path))
    assert (found, unchecked) == ([], []), (found, unchecked)


@pytest.mark.parametrize("literal, path", [
    ('"//host/share/x.lua"', "//host/share/x.lua"),
    ('"\\\\\\\\host\\\\share\\\\x.lua"', "\\\\host\\share\\x.lua"),
    ('"/\\\\host/share/x.lua"', "/\\host/share/x.lua"),
])
def test_a_load_from_a_network_share_is_listed_and_never_opened(tmp_path, monkeypatch,
                                                                literal, path):
    # QA Plan B, SA-9: on Windows a path that starts with two separators is a share on
    # another machine, and reading it means contacting that machine as the user. The check
    # reads what the code loads BEFORE the code is allowed to run.
    def never(path):
        raise AssertionError(f"opened {path}")
    monkeypatch.setattr(lua_check, "_read_script", never)
    monkeypatch.setattr(lua_check, "_is_absolute", ntpath.isabs)
    found, unchecked = lua_check.check(f"dofile({literal})", _api_file(tmp_path))
    assert found == [] and unchecked == [path]


@pytest.mark.parametrize("path, read", [("/", True), ("//", False), ("/a", True),
                                        ("//a", False), ("/a//b", True)])
def test_only_a_path_that_starts_with_two_separators_is_left_unread(monkeypatch, path, read):
    # the edges of QA Plan B SA-9's rule: one character, exactly two, and two further in
    monkeypatch.setattr(lua_check, "_is_absolute", lambda p: p.startswith("/"))
    assert lua_check._followed(path) is read


def test_a_quoted_path_is_read_only_when_its_text_is_what_the_engine_opens(tmp_path):
    # C86-10: the other quote inside a literal is fine; a doubled backslash is one backslash;
    # a lone backslash is an escape Lua drops ("C:\mods" opens "C:mods"), so it is listed
    bad = _write(tmp_path / "it's.lua", "ba.nope()")
    found, unchecked = lua_check.check('dofile("' + bad + '")', _api_file(tmp_path))
    assert len(found) == 1 and unchecked == []
    _, unchecked = lua_check.check('dofile("C:\\\\mods\\\\x.lua")', _api_file(tmp_path))
    assert unchecked == ["C:\\mods\\x.lua"]            # relative here: listed by its path
    _, unchecked = lua_check.check('dofile("C:\\mods\\x.lua")', _api_file(tmp_path))
    assert unchecked == ["dofile at line 1 (a path built at run time, or not a call)"]


def test_a_loader_reached_through_another_name_for_its_table_is_not_seen(tmp_path):
    # KNOWN HOLE (review of PR #104). The scanner knows `_G`, `mn` and `Mission` by those names
    # only: through another name for the table, a load or a sexp runner is neither read nor
    # listed, and `lua --require-checked` sends the code. Pinned so that closing the hole is a
    # change made on purpose, together with the guide's sentence about it.
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    for code in (f'local g = _G; g.dofile("{bad}")',
                 'local m = mn; m.runSEXP("( script-eval !x! )")',
                 'local m = Mission\nm.evaluateSEXP("( script-eval !x! )")'):
        assert lua_check.check(code, _api_file(tmp_path)) == ([], []), code
    # by the names the scanner knows, the same two are listed
    for code in (f'_G.dofile("{bad}")', 'mn.runSEXP("( script-eval !x! )")'):
        assert len(lua_check.check(code, _api_file(tmp_path))[1]) == 1, code


def test_a_method_named_like_a_loader_is_not_a_load(tmp_path):
    # C86-7 c (the method check may still refuse an unknown method; it is not a load)
    assert lua_check.check("t:load(); t:require(1)", _api_file(tmp_path))[1] == []


def test_a_window_that_starts_inside_a_name_is_not_a_declaration(tmp_path):
    # H86-1: the 200-character look-back began at the "f" of register_function(, so the load
    # read as a parameter of "function (" and was neither read nor listed
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    filler = "x" * (200 - len("function(") - len(", "))
    code = f'register_function({filler}, dofile("{bad}"))'
    at = code.index("dofile")
    assert code[at - 200:at].startswith("function(")           # the edge the fix is about
    found, _ = lua_check.check(code, _api_file(tmp_path))
    assert len(found) == 1 and str(bad) in found[0]


@pytest.mark.parametrize("form", ['dofile(\n  "{p}"  -- main script\n)',
                                  'dofile("{p}" --[[why]])'])
def test_a_comment_before_the_closing_parenthesis_is_still_read(tmp_path, form):
    # H86-4: the closing character is looked for where comments are blanked
    bad = _write(tmp_path / "bad.lua", "ba.nope()")
    found, unchecked = lua_check.check(form.format(p=bad), _api_file(tmp_path))
    assert len(found) == 1 and unchecked == []


def test_a_first_level_file_past_the_cap_is_listed_when_another_loads_it(tmp_path, monkeypatch):
    # MU-a: only files actually read at the first level are left out of the nested list
    monkeypatch.setattr(lua_check, "_FILES_MAX", 1)
    f1 = _write(tmp_path / "f1.lua", "x = 1")
    f0 = _write(tmp_path / "f0.lua", f'dofile("{f1}")')
    _, unchecked = lua_check.check(f'dofile("{f0}"); dofile("{f1}")', _api_file(tmp_path))
    assert unchecked == [f1, f"{f0}: {f1}"]


@pytest.mark.parametrize("code, listed", [
    # read: the first literal names the operator, run-time pieces fill names (W86-1)
    ('mn.runSEXP("( change-ship-class !" .. name .. "! !" .. me.Name .. "! )")', False),
    ("mn.evaluateSEXP('( is-event-true-delay !' .. ev .. '! 0 )')", False),
    ('mn.runSEXP("( alter-ship-flag !scannable! ( true ) ( false ) !" .. name .. "! )")', False),
    # listed: eval in a literal, the operator from a variable, no literal first, unclosed
    ('mn.runSEXP("( script-eval !" .. code .. "! )")', True),
    ('mn.runSEXP("( " .. op .. " !x! )")', True),
    ('mn.runSEXP(prefix .. "( send-message !x! )")', True),
    ('mn.runSEXP("( send-message !" .. x', True),
    # I86-1: a piece outside a name slot, a trailing piece, a call as a piece
    ('mn.runSEXP("( when " .. build_cond() .. " " .. action .. " )")', True),
    ('mn.runSEXP("( send-message !x! !High! 1 )" .. extra)', True),
    ('mn.runSEXP("( has-time-elapsed " .. t .. " )")', True),       # a number: listed
    ('mn.runSEXP("( send-message !" .. tostring(x) .. "! )")', True),
    # I86-2: a long string in the concatenation, eval in any case
    ('mn.runSEXP("( when ( true ) " .. [[( script-eval "x" )]] .. " )")', True),
    ('mn.runSEXP("( SCRIPT-EVAL !" .. x .. "! )")', True),
    # I86-6 a: a runner used as a value, then a call of the value
    ('local r = mn.runSEXP; r("( send-message !" .. x .. "! )")', True),
    # J86-1: a name outside a slot although a literal next to it ends or starts with "!"
    ('mn.runSEXP("( op !a!" .. x .. "!b! )")', True),
    ('mn.runSEXP("( op !" .. a .. "!" .. b .. "! )")', True),
    ('mn.runSEXP("( send-message !" .. x .. " )")', True),
    ('mn.runSEXP("!" .. x .. "!")', True),                           # no operator first
    ('mn.runSEXP("( script-ev" .. "al !" .. code .. "! )")', True),  # J86-4: split eval
    ('mn.runSEXP("( op !" ..x.. "! )")', False),                     # J86-2: no spaces
    ('mn.runSEXP("( send-message " .. "!x! )")', False),             # two literals
])
def test_sexp_text_built_from_names_is_read_and_anything_else_listed(tmp_path, code, listed):
    found, unchecked = lua_check.check(code, _api_file(tmp_path))
    assert found == [] and bool(unchecked) is listed, unchecked


@pytest.mark.parametrize("code", [
    "local load = 0\nload = load + 1\nreturn load",
    "for i, load in ipairs(t) do x = load end",
    "local function f(require) return require end",
    "local dofile = dofile\ndofile(p)",
    "local pairs, load = pairs, load\nload(src)()",                     # I86-4
    "local cfg = { load = 0.5 }\nlocal f = load(src)",                   # I86-3
    "dofile(p)\nlocal function f() local dofile = 1 end",
])
def test_a_local_that_reuses_a_loader_name_is_listed_at_its_uses(tmp_path, code):
    # which binding a use refers to needs scope analysis; guessing it hid real loads (#86
    # review I86-3/4), so a reused name is listed: noise, never a miss
    _, unchecked = lua_check.check(code, _api_file(tmp_path))
    assert unchecked, code


def test_require_checked_refuses_when_the_check_itself_failed(evalsess, monkeypatch):
    # W86-9: the "skipped: check error" path is refused too, with the reason in the message
    s, sent = evalsess
    def broken(*a, **k):
        raise ValueError("damaged cache")
    monkeypatch.setattr(docs, "cached_reference", broken)
    with pytest.raises(HarnessError) as e:
        game.lua(s.id, "return 1", require_checked=True)
    assert "check error: damaged cache" in e.value.message and sent == []


def test_the_repo_examples_are_fully_readable_without_an_api_cache(tmp_path):
    # I86-5: test_examples needs an api_docs cache, which CI lacks; what is listed does not
    # depend on the API, so the examples' unchecked lists are pinned here with the stub API
    examples = Path(__file__).parent.parent / "examples"
    files = sorted(examples.rglob("*.lua"))
    assert files
    for path in files:
        assert lua_check.check(path.read_text(encoding="utf-8"), _api_file(tmp_path))[1] == [], \
            path.name
