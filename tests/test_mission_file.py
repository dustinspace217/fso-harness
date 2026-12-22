"""mission_inspect: what is read from a mission file, by the engine's text rules, and the reply's
bounds. The missions here are small and made up; the reader was also run over 5,274 real ones."""
import json
import time

import pytest

from fsoctl import cli, mission_file
from fsoctl.errors import EXIT_NOT_FOUND, EXIT_REFUSED, EXIT_USAGE, HarnessError

MISSION = """#Mission Info
$Name: XSTR("Test; mission", -1)
#Players\t\t;! 1 total
#Objects\t\t;! 9 total
$Name: Alpha 1\t\t;! Object #0
$Class: GTF Myrmidon
$Team: Friendly
+Arrival Delay: 9
$Arrival Cue: ( false )
$name: Orion  ; the \"big\" one
$CLASS: GTD Orion
$Team: Hostile
+Arrival Delay: 753
$Arrival Cue: ( and
   ( has-time-elapsed 5 )
   ( is-destroyed-delay 0 "Alpha 1; ) (" )
)
/* cut from an early version: "*/
$Name: Gone" ; */
$Name: Gone too
*/
#Wings\t\t;! 1 total
$Name: Alpha
$Waves: 2
+Arrival delay: 0
$Arrival Cue: ( true )
$Ships: (\t\t;! 1 total
\t"Alpha 1"
)
#Events
$Formula: ( when ( true ) ( do-nothing ) )
+Name: First
;;FSO 3.6.8;; $Formula: ( when ( false ) ( do-nothing ) )
+Name: Second
+Chained: 8
$Annotations Start
+Comment: it was
$Formula: ( true )
+Name: Older
$end_multi_text
$Annotations End
;$Formula: ( when ( true ) ( do-nothing ) )
!*
$Formula: ( true )
*!
;;FSO 3.7.1;; !*
$Formula: ( true )
;;FSO 3.7.1;; *!
#Goals
$Type: Primary
+Name: Kill Orion
$MessageNew: XSTR("Kill it.
$Type: no goal
#Waypoints
$Formula: no condition", -1)
$end_multi_text
$Formula: ( is-destroyed-delay 0 "Orion" )
$Type: Bonus
+Name: Live
$Message: Stay alive
$Formula: ( true )
+Invalid
#Waypoints
#Messages
$Name: Not a ship
"""


def _file(tmp_path, text=MISSION, name="m.fs2"):
    p = tmp_path / name
    p.write_bytes(text if isinstance(text, bytes) else text.encode())
    return str(p)


@pytest.fixture(autouse=True)
def fs2(tmp_path, monkeypatch):
    monkeypatch.setenv("FS2PATH", str(tmp_path))


def test_every_section_is_read_by_the_engines_text_rules():
    assert mission_file.read(MISSION.encode()) == {
        "ships": [
            {"name": "Alpha 1", "class": "GTF Myrmidon", "team": "Friendly", "wing": "Alpha"},
            {"name": "Orion", "class": "GTD Orion", "team": "Hostile",
             "arrival": '(and (has-time-elapsed 5) (is-destroyed-delay 0 "Alpha 1; ) ("))',
             "arrival_delay": "753 s"}],
        "wings": [{"name": "Alpha", "waves": "2", "ships": ["Alpha 1"], "arrival": "(true)"}],
        "goals": [{"name": "Kill Orion", "type": "Primary",
                   "formula": '(is-destroyed-delay 0 "Orion")'},
                  {"name": "Live", "type": "Bonus", "starts_invalid": True, "formula": "(true)"}],
        "events": [{"name": "First", "formula": "(when (true) (do-nothing))"},
                   {"name": "Second", "formula": "(when (false) (do-nothing))",
                    "chained": "8 s after 'First'"}]}


def test_a_wing_takes_a_ship_by_its_exact_name():
    # the engine refuses such a mission (missionparse.cpp parse_wing); the row must not hide it
    rows = mission_file.read(MISSION.replace('\t"Alpha 1"', '\t"alpha 1"').encode())
    assert rows["ships"][0] == {"name": "Alpha 1", "class": "GTF Myrmidon", "team": "Friendly",
                                "arrival": "(false)", "arrival_delay": "9 s"}


@pytest.mark.parametrize("change", [
    lambda t: t.replace("\n", "\r\n").encode(), lambda t: t.replace("\n", "\r").encode(),
    lambda t: t.replace("#Events", "#Props\n$Name: Crate\n#Events").encode(),
    lambda t: t.replace("#Messages", "#Messages\n#Props").encode()])
def test_line_ends_and_props_change_nothing(change):
    assert mission_file.read(change(MISSION)) == mission_file.read(MISSION.encode())


def test_names_outside_ascii_in_either_encoding():
    text = MISSION.replace("Orion", "Königin")
    for data in (text.encode("utf-8"), text.encode("latin-1")):
        assert mission_file.read(data)["ships"][1]["name"] == "Königin"


@pytest.mark.parametrize("text, missing", [
    ("", "#Objects"), ("hello", "#Objects"), ("#Objects\n#Wings\n#Goals\n#Waypoints\n", "#Events"),
    ("#Wings\n#Objects\n#Events\n#Goals\n#Waypoints\n", "#Wings")])      # not in the engine's order
def test_a_file_that_is_no_mission_is_refused(tmp_path, text, missing):
    with pytest.raises(HarnessError) as e:
        mission_file.inspect(_file(tmp_path, text), [])
    assert e.value.code == EXIT_REFUSED
    assert f"no {missing} section" in e.value.message
    assert ".fs2" in e.value.hint


def test_a_chained_event_names_the_one_before_it_and_the_engines_unit(tmp_path):
    text = MISSION.replace("+Chained: 8\n",
                           '+Chained: 1800\n+Event Flags: ( "interval & delay use msecs" )\n')
    (row,) = mission_file.inspect(_file(tmp_path, text), [], name="Second")["events"]
    assert row["chained"] == "1800 ms after 'First'"
    at_once = mission_file.read(MISSION.replace("+Chained: 8", "+Chained: 0").encode())["events"]
    assert at_once[1]["chained"] == "0 s after 'First'"
    first = MISSION.replace("+Name: First\n", "+Name: First\n+Chained: 3\n")
    assert "chained" not in mission_file.read(first.encode())["events"][0]


@pytest.mark.parametrize("more, shown", [
    ('+Flags: ( "cargo-known" "reinforcement" )\n', {"reinforcement": True}),
    ('+Flags: ( "cargo-known" )\n', {}),
    # called, a reinforcement comes by another delay (hudsquadmsg.cpp), so its own says nothing
    ('+Arrival Delay: 35\n+Flags: ( "reinforcement" )\n', {"reinforcement": True}),
    ("$Arrival Location: Docking Bay\n$Arrival Anchor: Amaterasu\n",
     {"arrival_from": "Amaterasu"}),
    ("$Arrival Location: Near Ship\n$Arrival Anchor: Amaterasu\n", {}),
    ("+Docked With: Halab\n$Docker Point: a\n+Docked With: Orion ; x\n",
     {"docked_with": ["Halab", "Orion"]})])
def test_what_changes_when_a_cue_counts_is_in_the_row(more, shown):
    ship = mission_file.read(_big(1).replace("$Name: Ship 0\n", "$Name: Ship 0\n" + more).encode())
    assert ship["ships"][1] == {"name": "Ship 0", "class": "C", "team": "T",
                                "arrival": "(true)"} | shown
    if "docked_with" not in shown:
        text = MISSION.replace("$Name: Alpha\n", "$Name: Alpha\n" + more)
        wing = mission_file.read(text.encode())
        assert wing["wings"][0] == {"name": "Alpha", "waves": "2", "ships": ["Alpha 1"],
                                    "arrival": "(true)"} | shown


@pytest.mark.parametrize("old, new", [
    ("+Arrival Delay: 9\n", "+Docked With: orion\n"),           # either ship's line docks both,
    ("+Arrival Delay: 753\n", "+Docked With: Alpha 1\n")])      # and any letter case will do
def test_both_ships_of_a_docked_pair_say_so_and_so_does_a_wing(old, new):
    rows = mission_file.read(MISSION.replace(old, new).encode())
    assert [r["docked_with"] for r in rows["ships"]] == [["Orion"], ["Alpha 1"]]
    assert rows["wings"][0]["docked_with"] == ["Orion"]
    assert "docked_with" not in mission_file.read(MISSION.encode())["wings"][0]


def test_a_wing_does_not_name_its_own_ships_as_what_it_is_docked_with():
    text = MISSION.replace('\t"Alpha 1"', '\t"Alpha 1" "Orion"').replace(
        "+Arrival Delay: 9\n", "+Docked With: Orion\n")
    rows = mission_file.read(text.encode())
    assert "docked_with" not in rows["wings"][0]
    assert rows["ships"][0]["docked_with"] == ["Orion"]


def test_a_ship_wrecked_before_the_start_shows_no_cue():
    text = MISSION.replace("+Arrival Delay: 753\n", "+Destroy At: 1\n+Arrival Delay: 1\n")
    assert mission_file.read(text.encode())["ships"][1] == {
        "name": "Orion", "class": "GTD Orion", "team": "Hostile", "destroyed_before_start": True}
    text = MISSION.replace("+Arrival Delay: 9\n", "+Destroy At: 1\n")
    assert mission_file.read(text.encode())["ships"][0] == {
        "name": "Alpha 1", "class": "GTF Myrmidon", "team": "Friendly", "wing": "Alpha",
        "destroyed_before_start": True}


def test_a_pair_docked_by_both_lines_and_a_shared_partner_are_named_once():
    text = MISSION.replace("+Arrival Delay: 9\n", "+Docked With: Orion\n").replace(
        "+Arrival Delay: 753\n", "+Docked With: Alpha 1\n+Docked With: Alpha 2\n").replace(
        '\t"Alpha 1"', '\t"Alpha 1" "Alpha 2"')
    rows = mission_file.read(text.encode())
    assert [r["docked_with"] for r in rows["ships"]] == [["Orion"], ["Alpha 1", "Alpha 2"]]
    assert rows["wings"][0]["docked_with"] == ["Orion"]


def test_a_file_full_of_dock_lines_is_read_in_a_moment():
    lines = "".join(f"+Docked With: {i}\n" for i in range(60_000))
    text = MISSION.replace("+Arrival Delay: 9\n", lines).replace('\t"Alpha 1"', '\t"Alpha 1"' * 50)
    start = time.monotonic()
    assert len(mission_file.read(text.encode())["wings"][0]["docked_with"]) == 60_000
    assert time.monotonic() - start < 5         # 0.2 s here; quadratic if each were searched for


def test_a_file_far_larger_than_a_mission_is_refused(tmp_path):
    with pytest.raises(HarnessError) as e:
        mission_file.inspect(_file(tmp_path, MISSION + " " * 2 * 1024 ** 2), [])
    assert e.value.code == EXIT_REFUSED
    assert "bytes" in e.value.message


def test_a_comment_over_several_lines_still_ends_the_line_it_began_on():
    text = MISSION.replace("$Team: Friendly\n", "$Team: Friendly /* one\ntwo */ $Hotkey: 1\n")
    assert mission_file.read(text.encode())["ships"][0]["team"] == "Friendly"


def test_a_ship_whose_file_gives_no_delay_shows_none():
    assert mission_file.read(_big(1).encode())["ships"][1] == {
        "name": "Ship 0", "class": "C", "team": "T", "arrival": "(true)"}


def test_an_entry_without_a_key_says_nothing_of_the_next_one():
    rows = mission_file.read(MISSION.replace("$Team: Friendly\n", "").encode())["ships"]
    assert rows[0]["team"] == ""


def test_the_overview_names_goals_and_events_and_a_section_gives_their_conditions(tmp_path):
    path = _file(tmp_path)
    out = mission_file.inspect(path, [])
    assert out["mission"] == path
    assert out["counts"] == {"ships": 2, "wings": 1, "goals": 2, "events": 2}
    assert out["goals"] == [{"name": "Kill Orion", "type": "Primary"},
                            {"name": "Live", "type": "Bonus", "starts_invalid": True}]
    assert out["events"] == [{"name": "First"}, {"name": "Second"}]
    assert out["source"] == path
    assert not {"left_out", "hint", "skipped_archives"} & set(out)
    out = mission_file.inspect(path, [], section="events")
    assert out["events"][1] == {"name": "Second", "formula": "(when (false) (do-nothing))",
                                "chained": "8 s after 'First'"}
    assert not {"ships", "wings", "goals"} & set(out)


def test_a_name_picks_entries_in_every_section(tmp_path):
    out = mission_file.inspect(_file(tmp_path), [], name="alpha*")
    assert [r["name"] for s in ("wings", "ships") for r in out[s]] == ["Alpha", "Alpha 1"]
    assert out["goals"] == out["events"] == []
    (event,) = mission_file.inspect(_file(tmp_path), [], name="first")["events"]
    assert event["formula"] == "(when (true) (do-nothing))"
    with pytest.raises(HarnessError) as e:
        mission_file.inspect(_file(tmp_path), [], section="wings", name="Orion")
    assert e.value.code == EXIT_NOT_FOUND
    assert "'Orion'" in e.value.message
    assert "*" in e.value.hint


def test_a_name_with_brackets_is_found_as_it_is_written(tmp_path):
    path = _file(tmp_path, MISSION.replace("+Name: First", "+Name: Select [2]"))
    assert len(mission_file.inspect(path, [], name="select [2]")["events"]) == 1


def _big(ships, cue="( true )"):
    rows = "".join(f"$Name: Ship {i}\n$Class: C\n$Team: T\n$Arrival Cue: {cue}\n"
                   for i in range(ships))
    return MISSION.replace("$name: Orion", rows + "$name: Orion")


def test_a_reply_is_bounded_and_counts_what_it_leaves_out(tmp_path):
    path = _file(tmp_path, _big(2000, '( is-destroyed-delay 0 "' + "x" * 400 + '" )'))
    for total, kw in ((2002, {}), (2002, {"section": "ships"}), (2002, {"name": "*"}),
                      (2000, {"name": "Ship*", "section": "ships"})):
        out = mission_file.inspect(path, [], **kw)
        rows = {s: out.get(s, []) for s in mission_file.SECTIONS}
        assert len(json.dumps(rows)) <= mission_file._REPLY_CHARS + 60      # the four names
        assert len(out["ships"]) + out["left_out"]["ships"] == total
        assert out["ships"]
        assert out["hint"]


def test_a_full_section_leaves_the_others_their_room(tmp_path):
    many = "".join(f"$Formula: ( true )\n+Name: Event {i}\n" for i in range(5000))
    path = _file(tmp_path, _big(2000).replace("#Goals", many + "#Goals"))
    out = mission_file.inspect(path, [])
    assert set(out["left_out"]) == {"ships", "events"}
    assert out["wings"]
    assert out["goals"]
    sizes = [len(json.dumps(out[s])) for s in ("events", "ships")]
    assert min(sizes) > mission_file._REPLY_CHARS // 3


def test_a_long_condition_is_cut_unless_its_name_is_asked_for(tmp_path):
    path = _file(tmp_path, _big(1, '( is-destroyed-delay 0 "' + "x" * 400 + '" )'))
    cut = mission_file.inspect(path, [], section="ships")["ships"][1]["arrival"]
    whole = mission_file.inspect(path, [], name="Ship 0")["ships"][0]["arrival"]
    assert whole == '(is-destroyed-delay 0 "' + "x" * 400 + '")'
    assert cut == f"{whole[:200]}... ({len(whole) - 200} more characters)"


@pytest.mark.parametrize("text", ["x", "Ж", '\\'])       # one, and more than one, byte as JSON
@pytest.mark.parametrize("kw", [{}, {"section": "events"}])
def test_a_condition_asked_for_by_name_is_never_left_out_for_its_length(tmp_path, text, kw):
    for n, cut in ((2_000, False), (100_000, True)):
        path = _file(tmp_path, MISSION.replace("( do-nothing ) )\n+Name: First",
                                               f'( send "{text * n}" ) )\n+Name: First'))
        (row,) = mission_file.inspect(path, [], name="First", **kw)["events"]
        assert ("more characters)" in row["formula"]) == cut
        assert len(json.dumps(row)) <= mission_file._REPLY_CHARS
        assert row["formula"].count(text) >= 1_000


def test_a_mission_in_a_mod_folder_is_found_by_name(tmp_path):
    folder = tmp_path / "MyMod" / "data" / "missions"
    folder.mkdir(parents=True)
    _file(folder)
    assert mission_file.inspect("m.fs2", ["MyMod"])["source"] == str(folder / "m.fs2")


def test_the_mod_list_is_the_one_a_launch_would_use(tmp_path):
    # issue #54: a mod that is not there, or is spelled another way, must not give the retail file
    for folder, team in (("MyMod/", "Modded"), ("", "Retail")):
        data = tmp_path / folder / "data" / "missions"
        data.mkdir(parents=True)
        _file(data, MISSION.replace("Hostile", team))
    assert mission_file.inspect("m.fs2", ["MyMod"])["ships"][1]["team"] == "Modded"
    assert mission_file.inspect("m.fs2", ["mymod"])["ships"][1]["team"] == "Modded"
    with pytest.raises(HarnessError) as e:
        mission_file.inspect("m.fs2", ["NoSuchMod"])
    assert e.value.code == EXIT_USAGE


def test_a_damaged_archive_passed_over_is_named(tmp_path):
    data = tmp_path / "data" / "missions"
    data.mkdir(parents=True)
    (tmp_path / "MyMod").mkdir()
    (tmp_path / "MyMod" / "bad.vp").write_bytes(b"nonsense")
    _file(data)
    (bad,) = mission_file.inspect("m.fs2", ["MyMod"])["skipped_archives"]
    assert bad["archive"].endswith("bad.vp")


def test_the_verb_passes_its_options_on(tmp_path, capsys):
    (tmp_path / "MyMod" / "data" / "missions").mkdir(parents=True)
    _file(tmp_path / "MyMod" / "data" / "missions")
    assert cli.main(["--json", "mission_inspect", "m.fs2", "--mods", "MyMod",
                     "--section", "goals", "--name", "Live"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [g["name"] for g in out["goals"]] == ["Live"]
    assert "ships" not in out
