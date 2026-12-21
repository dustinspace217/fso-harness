"""mission_inspect: what is read from a mission file, by the engine's text rules, and the reply's
bounds. The missions here are small and made up; the reader was also run over 5,274 real ones."""
import json

import pytest

from fsoctl import mission_file
from fsoctl.errors import EXIT_NOT_FOUND, EXIT_REFUSED, HarnessError

MISSION = """#Mission Info
$Name: XSTR("Test; mission", -1)
#Players\t\t;! 1 total
#Objects\t\t;! 9 total
$Name: Alpha 1\t\t;! Object #0
$Class: GTF Myrmidon
$Team: Friendly
$Arrival Cue: ( false )
$name: Orion  ; the \"big\" one
$CLASS: GTD Orion
$Team: Hostile
$Arrival Cue: ( and
   ( has-time-elapsed 5 )
   ( is-destroyed-delay 0 "Alpha 1; ) (" )
)
/* $Name: Gone
$Class: GTF Ulysses */
#Wings\t\t;! 1 total
$Name: Alpha
$Waves: 2
$Arrival Cue: ( true )
$Ships: (\t\t;! 1 total
\t"alpha 1"
)
#Events
$Formula: ( when ( true ) ( do-nothing ) )
+Name: First
;;FSO 3.6.8;; $Formula: ( when ( false ) ( do-nothing ) )
+Name: Second
;$Formula: ( when ( true ) ( do-nothing ) )
!* +Name: Third *!
#Goals
$Type: Primary
+Name: Kill Orion
$MessageNew: XSTR("$Type: no goal", -1)
$end_multi_text
$Formula: ( is-destroyed-delay 0 "Orion" )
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
             "arrival": '(and (has-time-elapsed 5) (is-destroyed-delay 0 "Alpha 1; ) ("))'}],
        "wings": [{"name": "Alpha", "waves": "2", "ships": ["alpha 1"], "arrival": "(true)"}],
        "goals": [{"name": "Kill Orion", "type": "Primary",
                   "formula": '(is-destroyed-delay 0 "Orion")'}],
        "events": [{"name": "First", "formula": "(when (true) (do-nothing))"},
                   {"name": "Second", "formula": "(when (false) (do-nothing))"}]}


@pytest.mark.parametrize("change", [
    lambda t: t.replace("\n", "\r\n").encode(), lambda t: t.replace("\n", "\r").encode(),
    lambda t: b"\xef\xbb\xbf" + t.encode(),
    lambda t: t.replace("#Events", "#Props\n$Name: Crate\n#Events").encode()])
def test_line_ends_a_byte_order_mark_and_props_change_nothing(change):
    assert mission_file.read(change(MISSION)) == mission_file.read(MISSION.encode())


def test_names_outside_ascii_in_either_encoding():
    text = MISSION.replace("Orion", "Königin")
    for data in (text.encode("utf-8"), text.encode("latin-1")):
        assert mission_file.read(data)["ships"][1]["name"] == "Königin"


@pytest.mark.parametrize("text", ["", "hello", "#Objects\n#Wings\n#Goals\n#Waypoints\n",
                                  "#Wings\n#Objects\n#Events\n#Goals\n#Waypoints\n"])
def test_a_file_that_is_no_mission_is_refused(tmp_path, text):
    with pytest.raises(HarnessError) as e:
        mission_file.inspect(_file(tmp_path, text), [])
    assert e.value.code == EXIT_REFUSED


def test_an_entry_without_a_key_says_nothing_of_the_next_one():
    rows = mission_file.read(MISSION.replace("$Team: Friendly\n", "").encode())["ships"]
    assert rows[0]["team"] == ""


def test_the_overview_names_goals_and_events_and_a_section_gives_their_conditions(tmp_path):
    path = _file(tmp_path)
    out = mission_file.inspect(path, [])
    assert out["counts"] == {"ships": 2, "wings": 1, "goals": 1, "events": 2}
    assert out["goals"] == [{"name": "Kill Orion", "type": "Primary"}]
    assert out["events"] == [{"name": "First"}, {"name": "Second"}]
    assert out["source"] == path
    assert not {"left_out", "hint", "skipped_archives"} & set(out)
    out = mission_file.inspect(path, [], section="events")
    assert out["events"][0]["formula"] == "(when (true) (do-nothing))"
    assert not {"ships", "wings", "goals"} & set(out)


def test_a_name_picks_entries_in_every_section(tmp_path):
    out = mission_file.inspect(_file(tmp_path), [], name="alpha*")
    assert [r["name"] for s in ("wings", "ships") for r in out[s]] == ["Alpha", "Alpha 1"]
    assert out["goals"] == out["events"] == []
    with pytest.raises(HarnessError) as e:
        mission_file.inspect(_file(tmp_path), [], section="wings", name="Orion")
    assert e.value.code == EXIT_NOT_FOUND


def _big(ships, cue="( true )"):
    rows = "".join(f"$Name: Ship {i}\n$Class: C\n$Team: T\n$Arrival Cue: {cue}\n"
                   for i in range(ships))
    return MISSION.replace("$name: Orion", rows + "$name: Orion")


def test_a_reply_is_bounded_and_counts_what_it_leaves_out(tmp_path):
    path = _file(tmp_path, _big(2000, '( is-destroyed-delay 0 "' + "x" * 400 + '" )'))
    for total, kw in ((2002, {}), (2002, {"section": "ships"}), (2002, {"name": "*"}),
                      (2000, {"name": "Ship*", "section": "ships"})):
        out = mission_file.inspect(path, [], **kw)
        rows = sum(len(json.dumps(r)) for s in mission_file.SECTIONS for r in out.get(s, []))
        assert rows <= mission_file._REPLY_CHARS
        assert len(out["ships"]) + out["left_out"]["ships"] == total
        assert out["ships"]
        assert out["hint"]
        assert ("section" in kw) or out["wings"]        # the others keep their room


def test_a_long_condition_is_cut_unless_its_name_is_asked_for(tmp_path):
    path = _file(tmp_path, _big(1, '( is-destroyed-delay 0 "' + "x" * 400 + '" )'))
    cut = mission_file.inspect(path, [], section="ships")["ships"][1]["arrival"]
    whole = mission_file.inspect(path, [], name="Ship 0")["ships"][0]["arrival"]
    assert whole == '(is-destroyed-delay 0 "' + "x" * 400 + '")'
    assert cut == f"{whole[:200]}... ({len(whole) - 200} more characters)"


def test_one_huge_condition_still_fits(tmp_path):
    path = _file(tmp_path, _big(1, '( is-destroyed-delay 0 "' + "x" * 100_000 + '" )'))
    (row,) = mission_file.inspect(path, [], section="ships", name="Ship 0")["ships"]
    assert "more characters)" in row["arrival"]
    assert len(json.dumps(row)) < mission_file._REPLY_CHARS


def test_a_mission_in_a_mod_folder_is_found_by_name(tmp_path):
    folder = tmp_path / "MyMod" / "data" / "missions"
    folder.mkdir(parents=True)
    _file(folder)
    assert mission_file.inspect("m.fs2", ["MyMod"])["source"] == str(folder / "m.fs2")
