"""lua_types: which kind of handle a chain reads from, and what that kind does not have (#86)."""
import json
import re
import time

import pytest

from fsoctl import lua_check, lua_types

EITHER = {"type": "alternative", "elements": ["number", "string"]}      # as the real file has it


def _of(name, kind="property", given="number", **kw):
    """One member as scripting.json writes it."""
    return {"name": name, "type": kind, "children": [],
            ("getterType" if kind == "property" else "returnType"): given, **kw}


def _index(given, *takes):
    """An __indexer with one overload for each type in `takes`."""
    return _of("__indexer", "operator", given,
               parameters=[[{"name": "i", "type": t, "optional": False}] for t in takes])


def _list(name, given):
    """A list inside a library, as mn.Ships."""
    return {"name": name, "type": "library", "shortName": "",
            "children": [_index(given, EITHER), _of("__len", "operator")]}


def _class(name, *members, parent=""):
    return {"type": "class", "name": name, "superClass": parent, "children": list(members)}


def _lib(name, short, *members):
    return {"type": "library", "name": name, "shortName": short, "children": list(members)}


# the shapes of the real reference, cut down to a few names of each kind
API = {"version": 2, "globalVars": [{"name": "Player", "type": "object"}], "elements": [
    _lib("Mission", "mn", _list("Ships", "ship"), _list("Weapons", "weapon"),
         _list("Goals", "mission_goal"), _list("Routes", "waypointlist"),
         _of("getObjectFromSignature", "function", "object"),
         _of("getWeapon", "function", "weapon")),
    _lib("HookVariables", "hv", _index("any", "string")),
    _lib("Audio", "ad", _list("Sounds", "sound"), _list("Sounds3D", "sound3D")),
    _lib("Tables", "tb", _list("Parsed", "parse_object")),
    _class("object", _of("Position", given="vector"), _of("isValid", "function", "boolean"),
           _of("getBreedName", "function", "string")),
    _class("ship", _index("subsystem", EITHER), _of("Name", given="string"),
           _of("PrimaryBanks", given="weaponbanktype"), _of("Target", given="object"),
           _of("Flags", given={"type": "map", "key": "string", "value": "boolean"}),
           _of("Submodels", given="submodels"), _of("Class", given="shipclass"),
           _of("warpOut", "function", "boolean"), parent="object"),
    _class("weapon", _of("Class", given="weaponclass"), _of("Target", given="object"),
           _of("LifeLeft"), parent="object"),
    _class("subsystem", _of("HitpointsLeft")),
    _class("vector", _index("number", "string", "number")),
    _class("shipclass", _of("Name", given="string"), _of("Seats")),
    _class("weaponclass", _of("Name", given="string"), _of("Speed")),
    _class("weaponbanktype", _index("weaponbank", "number"), _of("Linked", given="boolean"),
           _of("Rate")),
    _class("weaponbank", _of("WeaponClass", given="weaponclass"), _of("Armed", given="boolean"),
           _of("isValid", "function", "boolean")),
    _class("mission_goal", _of("Name", given="string")),
    # the engine documents this index with a class's own name; it takes a name too (model.cpp)
    _class("submodels", _index("submodel", "submodel")), _class("submodel", _of("NoCollide")),
    _class("waypointlist", _index("waypoint", "number"), _of("Name", given="string")),
    _class("waypoint", parent="object"),
    # a family without an index
    _class("sound", _of("Pitch"), _of("getFile", "function", "string")),
    _class("sound3D", _of("Velocity"), parent="sound"),
    # documented as a handle, a plain table in the engine (parse_object.cpp)
    _class("parse_object", _of("Subsystems", given="parse_subsystem")),
    _class("parse_subsystem", _of("Damage")),
]}


def _p(code, api=API):
    return lua_types.problems(lua_types.Api(api), lua_check.strip_comments_and_strings(code))


@pytest.mark.parametrize("code, what, kind", [
    # the two that ended a session, as agents wrote them (2026-10-15, probe-results section 19)
    ("local me = hv.Player; for i = 1, #me.PrimaryBanks do local b = me.PrimaryBanks[i]; "
     "if b:isValid() then x = tostring(b.Linked) end end", ".Linked", "weaponbank"),
    ("local w = mn.Weapons[1]\nba.print(w.Name)", ".Name", "weapon"),
    ('return mn.Ships["Alpha 1"].PrimaryBanks[1].Linked', ".Linked", "weaponbank"),
    ("return mn.Weapons[i + #t[1]].Name", ".Name", "weapon"),
    ("x = mn . Weapons [1] . Name", ".Name", "weapon"),
    ("s = 'a'..mn.Weapons[1].Name", ".Name", "weapon"),                  # after a concatenation
    ("local w = mn.Weapons[1]; s = 'a'.. w.Name", ".Name", "weapon"),
    ("mn.Weapons[1]:warpOut()", ":warpOut", "weapon"),                    # a method
    ("local W2 = mn.Weapons[1].Class; x = W2.Armed", ".Armed", "weaponclass"),
    ("local a = mn.Weapons[1]; local b = a; local c = b; x = c.Name", ".Name", "weapon"),
    ("local w = mn.Weapons[1]\nw = mn.Weapons[2]\nx = w.Name", ".Name", "weapon"),    # one kind
    ("mn.Weapons[1].Name = 'x'", ".Name", "weapon"),                     # a write ends it too
    ("local w = mn.Weapons[1]; row = { Name = w.Name }", ".Name", "weapon"),    # a table's key
    ("local s = ad.Sounds3D[1]; x = s.Pitch; y = s.Gain", ".Gain", "sound3D"),
    ("x = mn.Ships[1][2].Armed", ".Armed", "subsystem"),                 # a plain number
    ("local m = mn; local ws = m.Weapons; x = ws[1].Name", ".Name", "weapon"),      # an alias
    ("for i = 1, 3 do local w = mn.Weapons[i]; if w:isValid() then x = 1 elseif y then x = 2 "
     "else x = 3 end; z = w.Name end", ".Name", "weapon"),                # still in its block
    ("local w = mn.Weapons[1]; local f = function() return w.Name end", ".Name", "weapon"),
    ("do local w = mn.Weapons[1] end do local w = mn.Weapons[2]; x = w.Name end", ".Name",
     "weapon"),                                                           # the second block's own
    ("local w = mn.Weapons[1]; do local w = mn.Weapons[2] end x = w.Name", ".Name", "weapon"),
])
def test_a_member_of_another_kind_is_refused(code, what, kind):
    found = _p(code)
    assert len(found) == 1 and found[0].startswith(
        f"{what}: the handle here is a {kind}, which has no '{what[1:]}' (classes that have it: "
        ), found


def test_the_refusal_names_who_has_the_member():
    assert _p("x = mn.Ships[1].PrimaryBanks[1].Linked") == [
        ".Linked: the handle here is a weaponbank, which has no 'Linked' (classes that have it: "
        "weaponbanktype)"]
    assert _p("x = mn.Weapons[1].Nope")[0].endswith("(classes that have it: none)")
    six = {**API, "elements": [*API["elements"],
                               *(_class(f"z{i}", _of("Name")) for i in range(1))]}
    assert _p("x = mn.Weapons[1].Name", six)[0].endswith(
        "(classes that have it: mission_goal, ship, shipclass, waypointlist, weaponclass, z0)")
    more = {**six, "elements": [*six["elements"], _class("z1", _of("Name"))]}
    assert _p("x = mn.Weapons[1].Name", more)[0].endswith("weaponclass, z0 and 1 more)")


@pytest.mark.parametrize("code", [
    'local s = mn.Ships["Alpha 1"]; x = s.Name .. s.Position.x .. s.PrimaryBanks[1].Armed',
    "x = mn.Ships[1].PrimaryBanks.Linked",                      # the right kind
    "x = mn.Weapons[1].Position; mn.Weapons[1]:isValid()",      # from the parent class
    "x = ad.Sounds[1].Velocity",                                # from a derived one
    "x = mn.Ships[1].engine; y = mn.Ships[1].Linked",           # a ship takes subsystem names
    "x = hv.Player.engine; y = mn.Ships[1].Target.engine",      # so may an object
    "x = mn.Ships[1].Position.w",                               # so does a vector
    "x = mn.Ships[1].Target.Name; y = hv.Player.Name",          # an object may be a ship
    "x = mn.Ships[1].Target.LifeLeft",                          # or a weapon
    "x = mn.Ships[1].Target.Class.Speed; y = mn.Ships[1].Target.Class.Seats",   # by Class
    "x = mn.getObjectFromSignature(3).Name; y = mn.getWeapon(3).Name",      # a call's result
    "x = mn.Ships[1].Name:lower(); y = mn.Weapons[1].Class.Name:sub(1, 3)",  # a string's methods
    "x = hv.Weapon.Name; y = hv.Self.Linked; z = hv['Weapon'].Name",        # not typed
    "x = mn.Ships[1].Flags.cargo",                              # a map
    "x = mn.Ships[1].Submodels.turret01.NoCollide; y = mn.Ships[1].Submodels.turret01:isValid()",
    # a string in brackets is the member, not the index (ade.cpp), and a name may hold one
    "x = mn.Ships[1]['Name']:lower(); y = mn.Ships['Alpha 1']['Position'].x",
    "x = mn.Ships[1][k].x; y = mn.Ships[1].PrimaryBanks['Linked'].x",
    # a variable may hold a member's name where a member gives more than a number
    "for _, f in ipairs({'Name'}) do x = mn.Routes[1][f]:lower() end",
    "x = mn.Routes[1]['Na'..'me']:lower()",
    "x = Mission.Goals[1].Status; y = ui.Goals[1].Status",      # words code uses for its own
    "local x = mn.Goals[1].Name..'.'",                          # what follows is no member
    "x = mn.Weapons[1", "x = mn.Weapons[1].",                   # cut-off code
    f"x = mn.Weapons[{'1 + ' * 200}1].Name",                    # an index too long to read
    "-- mn.Weapons[1].Name", "x = 'mn.Weapons[1].Name'",
    "x = other.mn.Weapons[1].Name",                             # not the library
    "local mn = {}; x = mn.Weapons[1].Name",                    # the code's own table
    "function f(mn) return mn.Weapons[1].Name end",
    # a global outlives the text: an earlier call, or a function it left, may have set it
    "cur = mn.Weapons[1]; pick(); return cur.Name",
    "if not cur then cur = mn.Weapons[1] end return cur.Name",
    "function cls(i) local cur = mn.Weapons[i]; return cur.Class.Name end return cur.Name",
    "do local cur = mn.Weapons[1] end return cur.Name",
    "if a then local cur = mn.Weapons[1] else x = cur.Name end",
    "if a then local cur = mn.Weapons[1] elseif b then x = cur.Name end",
    "repeat local cur = mn.Weapons[1] until b; x = cur.Name",
    "do local cur = mn.Weapons[1]; if a then b() end local z = 1 end return cur.Name",
    "x = cur.Name; local cur = mn.Weapons[1]",                  # before it is declared
    "row = { tgt = mn.Weapons[1] }; return tgt.Name",           # a table's key is no variable
    "local w = mn.Weapons[1]; return cfg . w . Name",           # a field of that name
    # a list assignment right after another list, or in a loop over pairs
    "local w = mn.Weapons[1]\nfor i, s in ipairs(q) do w, n = s, i end\nx = w.Name",
    "local w = mn.Weapons[1]\nlocal a, b = nil, nil\nw, n = q(), 1\nx = w.Name",
    "local w = mn.Weapons[1]\nlocal a, b\nw, n = q(), 1\nx = w.Name",
    "local self = mn.Weapons[1]; function T:label() return self.Name end",
    "local arg = mn.Weapons[1]; function f(...) return arg.n end",          # Lua 5.1 binds arg
])
def test_what_is_right_or_not_settled_passes(code):
    assert _p(code) == []


@pytest.mark.parametrize("more", [
    "w = mn.Ships[1]", "w = f()", "w = 3", "function g(a, w) end", "g(function(w) end)",
    "for w = 1, 3 do end", "for i, w in q do end", "local w", "do local w end",
    "do local w; end", "local v, w = 1, 2", "do local v, w end", "w, v = q()", "t.x, w = q()",
    "w,\nv = mn.Ships[1], 2", "w, seen[key(1)] = mn.Ships[1], true", "w, f(1).y, t[u[1]] = q()",
    "w, seen[ids[n].id] = mn.Ships[1], true", "w, t[a[i] + 1] = q()", "w, f(g(1)).y = q()",
    "v, w, t[a[b[1]].c] = q()", f"w, t[{'1 + ' * 60}1] = q()",
    "function w() end", "function w () end", "local function w() end", "t = { w = mn.Ships[1] }",
    "local W, w = 1", "for W, w in q do end"])
def test_a_local_with_any_other_value_is_not_followed(more):
    assert _p("local w = mn.Weapons[1]\nx = w.Name") != []       # followed without `more`
    assert _p(f"local w = mn.Weapons[1]; {more}\nx = w.Name") == []
    big = re.sub(r"\bw\b", "W2", more)                            # a name with a capital
    assert _p(f"local W2 = mn.Weapons[1]; {big}\nx = W2.Name") == []


@pytest.mark.parametrize("value", [
    "mn.Weapons[1] or mn.Ships[1]", "mn.Weapons[1] and mn.Ships[1]", "mn.Weapons[1] == nil",
    "(mn.Weapons[1])", "-mn.Weapons[1]", "mn.Weapons[1], 2", "mn.Weapons[1]:getBreedName()"])
def test_a_value_that_is_more_than_a_chain_is_not_followed(value):
    assert _p(f"local w = {value}\nx = w.Name") == []


def test_a_library_another_text_of_the_call_rebinds_is_not_followed(tmp_path):
    api = tmp_path / "scripting.json"
    api.write_text(json.dumps(API), encoding="utf-8")
    lib = tmp_path / "lib.lua"           # named with "/": a backslash starts an escape in Lua
    code = f'dofile("{lib.as_posix()}"); x = mn.Weapons[1].Name'
    lib.write_text("mn = {}", encoding="utf-8")
    assert lua_check.check(code, api) == ([], [])
    lib.write_text("mm = {}", encoding="utf-8")
    assert len(lua_check.check(code, api)[0]) == 1


@pytest.mark.parametrize("odd", [
    {}, {"elements": [{}]}, {"elements": [{"type": "class", "name": "a"}]},
    {"elements": [_lib("Mission", "mn", {"type": "function"}, {"name": "x"},
                       {"type": "library"})]},
    {"elements": [], "globalVars": [{}, {"name": "Player"}, {"name": "P", "type": {"a": 1}}]},
    {"elements": [_class("a", _of("X"), parent="b"), _class("b", _of("Y"), parent="a")]},
    {"elements": [_class("a", {"name": "__indexer", "type": "operator"}, parent="gone")]},
], ids=lambda o: str(len(str(o))))
def test_an_odd_reference_does_not_stop_the_other_checks(tmp_path, odd):
    # a class that is its own ancestor, a parent that is not there, entries without a name
    assert lua_types.Api(odd).get("a", "Z") in (None, lua_types.MISSING)
    api = tmp_path / "scripting.json"
    api.write_text(json.dumps(odd), encoding="utf-8")
    assert lua_check.check("ci:useButtonControl(-1)", api)[0]


@pytest.mark.parametrize("code", [
    "function f(" * 50000, "function f " * 80000, "mn.Ships[" * 40000, "a," * 300000,
    "a , b [ " * 60000, "for a," * 60000, "local a " * 60000, "w = mn.Weapons[1] " * 20000,
    "mn.Ships[1]" + ".Target" * 60000, "local w = mn.Weapons[1] do " * 20000,
    "do local w = mn.Weapons[1] end " * 30000, "a, f(g(1 " * 50000, "]" * 500000],
    ids=lambda c: c[:12].strip())
def test_odd_code_takes_no_long_time(code):
    # near the size of the largest file read (1 MiB); each takes about a second or less
    start = time.monotonic()
    _p(code)
    lua_check.problems_in(code, code, {"mn": {"Ships"}, "Mission": {"Ships"}})
    assert time.monotonic() - start < 10


@pytest.mark.parametrize("cls, member", sorted(lua_types._TABLES))
def test_what_the_engine_gives_as_a_table_is_not_judged(cls, member):
    api = {"elements": [_lib("Tables", "tb", _list("L", cls)), _class(cls, _of(member, given="k")),
                        _class("k", _of("X"))]}
    assert _p(f"x = tb.L[1].{member}.count", api) == []
    api["elements"][1] = _class(cls, _of("Other", given="k"))
    assert len(_p("x = tb.L[1].Other.count", api)) == 1


def test_check_reports_each_member_once_and_reads_loaded_files(tmp_path):
    api = tmp_path / "scripting.json"
    api.write_text(json.dumps(API), encoding="utf-8")
    lib = tmp_path / "lib.lua"           # named with "/": a backslash starts an escape in Lua
    lib.write_text("local w = mn.Weapons[2]\nreturn w.Name", encoding="utf-8")
    found, _ = lua_check.check(f'dofile("{lib.as_posix()}"); x = mn.Weapons[1].Bogus; '
                               "y = mn.Weapons[1].Name", api)
    mine = [f for f in found if not f.startswith(lib.as_posix())]
    assert [f.split(":")[0] for f in mine] == [".Bogus", ".Name"]
    assert "no class or library in this build's API" in found[0]
    assert found[-1].startswith(f"{lib.as_posix()}: .Name: the handle here is a weapon")
