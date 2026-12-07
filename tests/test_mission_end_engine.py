"""Engine tier: a run's final look, on a real build (issue #32, item 1).

Plays a copy of the test mission, with three more events, to its end and reads the event log
from the debriefing:
    bounded-run pytest -m engine -p no:xdist tests/test_mission_end_engine.py
with FSO_BIN and FS2PATH set. WHY a real engine: what the event sexps answer at a mission's end
(not yet for an event of the current frame while the mission is on, everything once it is
stopped, the debriefing's own rewrites a frame later) is the engine's doing, and the Lua
stand-in answers whatever a test tells it to.
"""
from pathlib import Path

import pytest

from fsoctl import launcher, observe, scratch, vp
from fsoctl.launcher import LaunchRequest
from tests.engine_helpers import MISSION, MODS, wait_hb

pytestmark = pytest.mark.engine

# "HEnd Late" turns true 0.2 s before the end, after the once-a-second pass of that second.
# "HEnd Now" ends the mission in the evaluation that turns it true. "HEnd Never" never fires.
_EVENTS = "".join(
    f"$Formula: ( when \r\n   ( > ( mission-time-msecs ) {ms} ) \r\n   ( {then} ) \r\n)\r\n"
    f"+Name: {name}\r\n+Repeat Count: 1\r\n+Interval: 1\r\n\r\n"
    for name, ms, then in (("HEnd Late", 5300, "do-nothing"), ("HEnd Now", 5500, "end-mission"),
                           ("HEnd Never", 99999999, "do-nothing")))


def _mission_text(fs2: Path) -> str:
    """The test mission's text, from the game folder's own archives."""
    for archive in sorted(fs2.glob("*.vp")):
        for hit in vp.list_files(str(archive), "*" + MISSION)["files"]:
            return vp.read_file(archive, hit["path"]).decode("latin-1")
    pytest.skip(f"{MISSION} is in no .vp archive of {fs2}")


def test_changes_after_the_last_pass_are_in_the_log_when_the_mission_has_ended(engine_env,
                                                                                tmp_runtime):
    fs2, fso = engine_env
    text = _mission_text(Path(fs2))
    at = text.index("#Goals")                    # the events section ends where the goals begin
    mod = scratch.create("mission end test")
    sid = None
    try:
        Path(mod["dirs"]["missions"], "hend.fs2").write_bytes(
            (text[:at] + _EVENTS + text[at:]).encode("latin-1"))
        r = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                          mission="hend.fs2", pilot_mode="create",
                                          skip_movies=True, dismiss_popups=True,
                                          skip_command_briefing=True, skip_briefing=True))
        sid = r["id"]
        wait_hb(sid, lambda hb: hb.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        wait_hb(sid, lambda hb: hb.get("state") == "GS_STATE_DEBRIEF", "the debriefing", 60)
        assert launcher.bridge_info(sid)["hooks"].get("On State End") == "installed"
        log = observe.events(sid, 0, 1000, ["event", "goal", "mission_end"])["events"]
    finally:
        if sid:
            launcher.stop(sid)
        scratch.remove(mod["name"])
    ends = [e["i"] for e in log if e["k"] == "mission_end"]
    assert len(ends) == 1, log
    seen = {name: [e for e in log if e["k"] == "event" and e["name"] == name]
            for name in ("HEnd Late", "HEnd Now", "HEnd Never")}
    for name in ("HEnd Late", "HEnd Now"):
        assert [(e["status"], e["was"]) for e in seen[name]] == [("true", "pending")], seen
    # the event of the mission's last frame reads "not yet" while the mission is on: only the
    # look after the stop can have logged it
    assert seen["HEnd Now"][0]["i"] > ends[0], (seen, ends)
    assert seen["HEnd Never"] == [], seen
    # nothing the debriefing does to open goals and unfired events is logged as a change
    after = [e for e in log if e["i"] > ends[0]]
    assert not [e for e in after if e["status"] in ("false", "failed")], after
