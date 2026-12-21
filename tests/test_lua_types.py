"""lua_types: which kind of handle a chain reads from, and what that kind does not have (#86)."""
import json
import time

import pytest

from fsoctl import lua_check, lua_types


def _of(name, kind="property", given="number", **kw):
    """One member as scripting.json writes it."""
    return {"name": name, "type": kind, "children": [],
            ("getterType" if kind == "property" else "returnType"): given, **kw}


def _index(given, *takes):
    """An __indexer that takes the types `takes`."""
    return _of("__indexer", "operator", given, parameters=[[{"name": "i", "type": list(takes)}]])


def _list(name, given):
    """A list inside a library, as mn.Ships."""
    return {"name": name, "type": "library", "shortName": "",
            "children": [_index(given, "number", "string"), _of("__len", "operator")]}


def _class(name, *members, parent=None):
    return {"type": "class", "name": name, "superClass": parent, "children": list(members)}


# the shape and the names of the real reference, cut down
API = {"version": 2, "globalVars": [{"name": "Player", "type": "object"}], "elements": [
    {"type": "library", "name": "Mission", "shortName": "mn", "children": [
        _list("Ships", "ship"), _list("Weapons", "weapon"), _list("Goals", "mission_goal"),
        _of("getObjectFromSignature", "function", "object")]},
    {"type": "library", "name": "HookVariables", "shortName": "hv", "children": []},
    _class("object", _of("Position", given="vector"), _of("isValid", "function", "boolean"),
           _of("getBreedName", "function", "string")),
    _class("ship", _index("subsystem", "number", "string"), _of("Name", given="string"),
           _of("PrimaryBanks", given="weaponbanktype"), _of("Target", given="object"),
           _of("Class", given="shipclass"), _of("warpOut", "function", "boolean"),
           parent="object"),
    _class("weapon", _of("Class", given="weaponclass"), _of("Target", given="object"),
           _of("LifeLeft"), parent="object"),
    _class("subsystem", _of("HitpointsLeft")),
    _class("vector", _index("number", "string")),
    _class("shipclass", _of("Name", given="string")),
    _class("weaponclass", _of("Name", given="string"), _of("Speed")),
    _class("weaponbanktype", _index("weaponbank", "number"), _of("Linked", given="boolean")),
    _class("weaponbank", _of("WeaponClass", given="weaponclass"), _of("Armed", given="boolean"),
           _of("isValid", "function", "boolean")),
    _class("mission_goal", _of("Name", given="string")),
]}


def _p(code):
    bare = lua_check.strip_comments_and_strings(code)
    return lua_types.problems(lua_types.Api(API), bare)


@pytest.mark.parametrize("code, what, kind", [
    # the two that ended a session, as agents wrote them (2026-10-15, probe-results section 19)
    ("local me = hv.Player; for i = 1, #me.PrimaryBanks do local b = me.PrimaryBanks[i]; "
     "if b:isValid() then x = tostring(b.Linked) end end", ".Linked", "weaponbank"),
    ("local w = mn.Weapons[1]\nba.print(w.Name)", ".Name", "weapon"),
    ('return mn.Ships["Alpha 1"].PrimaryBanks[1].Linked', ".Linked", "weaponbank"),
    ("return Mission.Weapons[i + #t[1]].Name", ".Name", "weapon"),       # the full library name
    ("x = mn . Weapons [1] . Name", ".Name", "weapon"),
    ("s = 'a'..mn.Weapons[1].Name", ".Name", "weapon"),                  # after a concatenation
    ("mn.Weapons[1]:warpOut()", ":warpOut", "weapon"),                    # a method
    ("local w\nw = 2\nlocal b = mn.Weapons[1].Class\nx = b.Armed", ".Armed", "weaponclass"),
    ("local a = mn.Weapons[1]; local b = a; local c = b; x = c.Name", ".Name", "weapon"),
    ("local w = mn.Weapons[1]\nw = mn.Weapons[2]\nx = w.Name", ".Name", "weapon"),   # one kind
    ("mn.Weapons[1].Name = 'x'", ".Name", "weapon"),                     # a write ends it too
    ("local w = mn.Weapons[1]; row = { Name = w.Name }", ".Name", "weapon"),    # a table's key
])
def test_a_member_of_another_kind_is_refused(code, what, kind):
    found = _p(code)
    assert len(found) == 1 and found[0].startswith(
        f"{what}: the handle here is a {kind}, which has no '{what[1:]}' (it belongs to: "), found


@pytest.mark.parametrize("code", [
    'local s = mn.Ships["Alpha 1"]; x = s.Name .. s.Position.x .. s.PrimaryBanks[1].Armed',
    "x = mn.Ships[1].PrimaryBanks.Linked",                      # the right kind
    "x = mn.Weapons[1].Position; mn.Weapons[1]:isValid()",      # from the parent class
    "x = mn.Ships[1].engine; y = mn.Ships[1].Linked",           # a ship takes subsystem names
    "x = mn.Ships[1].Position.w",                               # so does a vector
    "x = mn.Ships[1].Target.Name; y = hv.Player.Name",          # an object may be a ship
    "x = mn.Ships[1].Target.LifeLeft",                          # or a weapon
    "x = mn.getObjectFromSignature(3).Name",                    # a call's result
    "x = hv.Weapon.Name; y = hv.Self.Linked",                   # hook variables are not typed
    "local x = mn.Goals[1].Name..'.'",                          # what follows is no member
    "x = mn.Weapons[1", "x = mn.Weapons[1].",                   # cut-off code
    f"x = mn.Weapons[{'1 + ' * 200}1].Name",                    # an index too long to read
    "-- mn.Weapons[1].Name", "x = 'mn.Weapons[1].Name'",
    "x = other.mn.Weapons[1].Name",                             # not the library
    "local mn = {}; x = mn.Weapons[1].Name",                    # the code's own table
    "function f(mn) return mn.Weapons[1].Name end",
])
def test_what_is_right_or_not_settled_passes(code):
    assert _p(code) == []


@pytest.mark.parametrize("bind", [
    "local w = mn.Weapons[1]; w = mn.Ships[1]",                 # two kinds
    "local w = mn.Weapons[1]; w = f()", "local w = mn.Weapons[1]; w = 3",
    "local w = mn.Weapons[1] or mn.Ships[1]", "local w = mn.Weapons[1] and mn.Ships[1]",
    "local w = mn.Weapons[1] == nil", "local w = (mn.Weapons[1])", "local w = -mn.Weapons[1]",
    "local w = mn.Weapons[1]; function g(a, w) end", "local w = mn.Weapons[1]; g(function(w) end)",
    "local w = mn.Weapons[1]; for w = 1, 3 do end", "local w = mn.Weapons[1]; for i, w in q do end",
    "local w = mn.Weapons[1]; local w", "local w = mn.Weapons[1]; do local w end",
    "local w = mn.Weapons[1]; local v, w = 1, 2", "local w, v = mn.Weapons[1], 2",
    "local w = mn.Weapons[1]; w, v = q()", "local w = mn.Weapons[1]; t.x, w = q()",
    "local w = mn.Weapons[1]; function w() end", "local w = mn.Weapons[1]; local function w() end",
    "t = { w = mn.Ships[1] }; w = mn.Weapons[1]",
])
def test_a_name_with_any_other_value_is_not_followed(bind):
    assert _p(f"{bind}\nx = w.Name") == []
    assert _p("local w = mn.Weapons[1]\nx = w.Name") != []      # what the added part prevents


@pytest.mark.parametrize("code", [
    "function f(" * 50000, "mn.Ships[" * 40000, "a," * 300000, "for a," * 60000,
    "local a " * 60000, "w = mn.Weapons[1] " * 20000, "mn.Ships[1]" + ".Target" * 60000],
    ids=lambda c: c[:12].strip())
def test_odd_code_takes_no_long_time(code):
    # near the size of the largest file read; each takes under a second (the first two took more
    # than 20 before they were bounded)
    start = time.monotonic()
    _p(code)
    assert time.monotonic() - start < 20


def test_a_chain_of_names_is_followed_only_so_far():
    # bounded: each round of bindings() goes one name further
    steps = "\n".join(f"local a{i} = a{i - 1}" for i in range(1, 12))
    assert _p(f"local a0 = mn.Weapons[1]\n{steps}\nx = a3.Name")
    assert _p(f"{steps}\nlocal a0 = mn.Weapons[1]\nx = a11.Name") == []


def test_check_reports_each_member_once_and_reads_loaded_files(tmp_path):
    api = tmp_path / "scripting.json"
    api.write_text(json.dumps(API), encoding="utf-8")
    lib = tmp_path / "lib.lua"
    lib.write_text("local w = mn.Weapons[2]\nreturn w.Name", encoding="utf-8")
    found, _ = lua_check.check(f'dofile("{lib}"); x = mn.Weapons[1].Bogus; '
                               "y = mn.Weapons[1].Name", api)
    assert [f.split(":")[0] for f in found if not f.startswith(str(lib))] == [".Bogus", ".Name"]
    assert "no class or library in this build's API" in found[0]
    assert found[-1].startswith(f"{lib}: .Name: the handle here is a weapon")
