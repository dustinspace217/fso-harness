"""Engine tier: campaign play (issue #68) on a real build and the stock FreeSpace 2 campaign.

    bounded-run pytest -m engine -p no:xdist tests/test_campaign_engine.py
with FSO_BIN and FS2PATH set. WHY a real engine: whether the campaign starts, which mission it
starts, and when the loadout pools may be read are the engine's (mission_load_up_campaign, the
briefing's common_select_init); the Lua stand-in only answers what a test tells it to.
"""
import time
from pathlib import Path
from typing import Any

import pytest

from fsoctl import game, launcher, observe, scratch, session, vp, xinput
from fsoctl.launcher import LaunchRequest
from tests.engine_helpers import MODS, wait_hb

pytestmark = pytest.mark.engine

CAMPAIGN = "FreeSpace2.fc2"


def _launch(fso, **kw) -> str:
    """Start the stock campaign with every skip; return the session id."""
    base: dict[str, Any] = dict(
        binary=str(fso), mods=list(MODS), campaign=CAMPAIGN, pilot_mode="create",
        pilot_name="Camp", skip_movies=True, dismiss_popups=True,
        skip_command_briefing=True, skip_briefing=True)
    base.update(kw)
    return launcher.launch(LaunchRequest(**base))["id"]


def _records(sid: str) -> list[dict]:
    return observe.events(sid, kinds=["campaign"])["events"]


def _wait_record(sid: str, pred, what: str, timeout: float = 120) -> dict:
    """Poll the campaign records until one satisfies pred (bounded); fail naming what was seen."""
    end = time.monotonic() + timeout
    seen: list[dict] = []
    while time.monotonic() < end:
        seen = _records(sid)
        for r in seen:
            if pred(r):
                return r
        time.sleep(0.5)
    pytest.fail(f"no campaign record {what} in {timeout} s; records: {seen}")


def _gameplay(sid: str) -> dict:
    return wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")


def test_campaign_starts_its_first_mission_and_logs_both_handoffs(engine_env, tmp_runtime):
    _, fso = engine_env
    sid = _launch(fso)
    try:
        hb = _gameplay(sid)
        assert hb["switches"]["campaign"] == "done", hb
        assert hb["errors"] == 0, hb
        brief = _wait_record(sid, lambda r: r["screen"] == "briefing", "for the briefing")
        assert brief["campaign"] == "FreeSpace2"
        assert brief["mission"] == hb["mission"]          # the mission being played
        assert brief["previous"] is None                  # the campaign's first mission
        assert "next" not in brief
        assert game.sexp(sid, "( end-mission )", mode="run")["value"] is True
        wait_hb(sid, lambda h: h.get("state") == "GS_STATE_DEBRIEF", "GS_STATE_DEBRIEF")
        debrief = _wait_record(sid, lambda r: r["screen"] == "debriefing", "for the debriefing")
        assert debrief["mission"] == hb["mission"]
        # Ended at once, the training mission failed; its campaign branch repeats it.
        assert debrief["next"] == hb["mission"], debrief
        assert "ships" not in debrief
    finally:
        launcher.stop(sid)


def test_a_campaign_continues_from_an_earlier_sessions_pilot(engine_env, tmp_runtime):
    # Session A jumps the campaign to SM1-01 (ca.jumpToMission, keeping the campaign's loadout);
    # the engine saves the pilot's campaign file as the mission starts. Session B copies A's pilot
    # and must start at SM1-01, which also has a real loadout pool to read.
    _, fso = engine_env
    a = _launch(fso, allow_eval=True)
    b = None
    try:
        _gameplay(a)
        game.post_event(a, "GS_EVENT_END_GAME")
        wait_hb(a, lambda h: h.get("state") == "GS_STATE_MAIN_MENU", "GS_STATE_MAIN_MENU")
        # lua replies carry the value as text
        assert game.lua(a, 'return ca.jumpToMission("SM1-01.fs2", false, true)')["value"] == "true"
        sm1 = _wait_record(a, lambda r: r["screen"] == "briefing" and r["mission"] == "SM1-01",
                           "for SM1-01's briefing")
        assert sm1["previous"] == "Training-3"
        # SM1-01's +Weaponry Pool, less what the default loadout put on the player's wing
        assert sm1["weapons"].get("Tempest", 0) > 0, sm1
        _gameplay(a)
        players = session.prefs_dir(session.load(a)) / "data" / "players"
        launcher.stop(a)
        b = _launch(fso, pilot_mode="existing", pilot_source=str(players))
        resumed = _wait_record(b, lambda r: r["screen"] == "briefing", "for B's briefing")
        assert resumed["mission"] == "SM1-01" and resumed["previous"] == "Training-3", resumed
        hb = _gameplay(b)
        assert hb["switches"]["campaign"] == "done" and hb["errors"] == 0, hb
    finally:
        for s in (a, b):
            if s:
                launcher.stop(s)


# A three-mission scratch campaign from copies of SM1-01: hca (its one goal made true at once, so
# it can be won) leads to hcb, which leads to hcc, a red-alert mission. The campaign file format
# is the stock one (data/missions/FreeSpace2.fc2).
_CAMPAIGN = """$Name: Harness test
$Type: single
+Description:
XSTR("A harness test campaign.", -1)
$end_multi_text

+Starting Ships: ( "GTF Ulysses" "GTF Myrmidon" )

+Starting Weapons: ( "Subach HL-7" "Akheton SDG" "Rockeye" "Tempest" )

$Mission: hca.fs2
+Flags: 0
+Formula: ( cond ( ( true ) ( next-mission "hcb.fs2" ) ) )
+Level: 0
+Position: 0

$Mission: hcb.fs2
+Flags: 0
+Formula: ( cond ( ( true ) ( next-mission "hcc.fs2" ) ) )
+Level: 1
+Position: 0

$Mission: hcc.fs2
+Flags: 0
+Level: 2
+Position: 0

#End
"""


def _sm1_01(fs2: Path) -> str:
    for archive in sorted(p for p in fs2.iterdir() if p.suffix.lower() == ".vp"):
        for hit in vp.list_files(str(archive), "*/SM1-01.fs2")["files"]:
            if Path(hit["path"]).name.lower() == "sm1-01.fs2":
                return vp.read_file(archive, hit["path"]).decode("latin-1")
    pytest.skip(f"SM1-01.fs2 is in no .vp archive of {fs2}")


def _campaign_mod(fs2: Path) -> dict:
    text = _sm1_01(fs2)
    goal = text[text.index("$Formula:", text.index("#Goals")):text.index("#Waypoints")]
    won = text.replace(goal, "$Formula: ( true )\r\n\r\n")
    assert won.count("+Red Alert: 0") == 1
    mod = scratch.create("campaign handoff test")
    missions = Path(mod["dirs"]["missions"])
    (missions / "hcamp.fc2").write_bytes(_CAMPAIGN.encode("latin-1"))
    (missions / "hca.fs2").write_bytes(won.encode("latin-1"))
    (missions / "hcb.fs2").write_bytes(won.encode("latin-1"))
    (missions / "hcc.fs2").write_bytes(won.replace("+Red Alert: 0", "+Red Alert: 1")
                                       .encode("latin-1"))
    return mod


def _win_and_accept(sid: str, mission: str) -> dict:
    """In gameplay of `mission`: let its goal come true, end it, accept the debriefing (its
    hotkey, as the guide says); return the debriefing record."""
    wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY" and h.get("mission") == mission
            and (h.get("mission_time") or 0) >= 3, f"{mission} gameplay")
    assert game.sexp(sid, "( end-mission )", mode="run")["value"] is True
    wait_hb(sid, lambda h: h.get("state") == "GS_STATE_DEBRIEF", "GS_STATE_DEBRIEF")
    rec = _wait_record(sid, lambda r: r["screen"] == "debriefing" and r["mission"] == mission,
                       f"for {mission}'s debriefing")
    xinput.keys(sid, ["ctrl+Return"])
    return rec


def test_a_won_mission_hands_off_with_its_unlock_and_a_red_alert_is_recorded(engine_env,
                                                                              tmp_runtime):
    # QA TA-12 (the normal handoff), XFA-1 (unlocks), CR-1/SL-1 (red alert under every skip).
    fs2, fso = engine_env
    mod = _campaign_mod(Path(fs2))
    sid = None
    try:
        sid = _launch(fso, mods=[mod["name"], *MODS], campaign="hcamp.fc2", allow_eval=True)
        first = _wait_record(sid, lambda r: r["screen"] == "briefing", "for hca's briefing")
        assert first["mission"] == "hca" and "Prometheus S" not in first["allowed_weapons"]
        _gameplay(sid)
        game.sexp(sid, '( allow-weapon "Prometheus S" )', mode="run")
        debrief = _win_and_accept(sid, "hca")
        assert debrief["next"] == "hcb", debrief
        second = _wait_record(sid, lambda r: r["screen"] == "briefing" and r["mission"] == "hcb",
                              "for hcb's briefing")
        assert second["previous"] == "hca"
        assert "Prometheus S" in second["allowed_weapons"], second
        _win_and_accept(sid, "hcb")
        red = _wait_record(sid, lambda r: r["screen"] == "red_alert", "for hcc's red alert")
        assert red["mission"] == "hcc" and red["previous"] == "hcb"
        hb = wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY"
                     and h.get("mission") == "hcc", "hcc gameplay")
        assert hb["errors"] == 0, hb
    finally:
        try:
            if sid:
                launcher.stop(sid)
        finally:
            scratch.remove(mod["name"])
