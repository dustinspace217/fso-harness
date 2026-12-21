"""Engine tier: what `stop` leaves in the event log (issue #32 item 11).

    bounded-run pytest -m engine -p no:xdist tests/test_stop_look_engine.py
with FSO_BIN and FS2PATH set. WHY a real engine: whether a stop closes the mission (from gameplay
SIGTERM becomes SDL's quit, which closes it; from the pause screen nothing does) is the engine's
doing, and the Lua stand-in answers whatever a test tells it to.
"""
from pathlib import Path

import pytest

from fsoctl import game, launcher, observe, scratch
from fsoctl.launcher import LaunchRequest
from tests.engine_helpers import MODS, wait_hb
from tests.test_mission_end_engine import _mission_text

pytestmark = pytest.mark.engine

# "HStop Soon" turns true at 2.3 s: after the once-a-second pass of second 2, before the pause.
_EVENT = ("$Formula: ( when \r\n   ( > ( mission-time-msecs ) 2300 ) \r\n   ( do-nothing ) \r\n)"
          "\r\n+Name: HStop Soon\r\n+Repeat Count: 1\r\n+Interval: 1\r\n\r\n")


def _launch(fs2: str, fso, mod: dict) -> str:
    """Launch the test mission with the one added event; return the session id at gameplay."""
    text = _mission_text(Path(fs2))
    at = text.index("#Goals")
    Path(mod["dirs"]["missions"], "hstop.fs2").write_bytes(
        (text[:at] + _EVENT + text[at:]).encode("latin-1"))
    r = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                      mission="hstop.fs2", pilot_mode="create",
                                      skip_movies=True, dismiss_popups=True,
                                      skip_command_briefing=True, skip_briefing=True))
    return r["id"]


def test_a_stop_from_the_pause_screen_logs_the_last_changes(engine_env, tmp_runtime):
    fs2, fso = engine_env
    mod = scratch.create("stop look test")
    sid = None
    try:
        sid = _launch(fs2, fso, mod)
        wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        game.set_time(sid, pause=True)
        t0 = float(wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PAUSED",
                           "the pause").get("mission_time") or 0)
        if t0 > 2.0:
            pytest.skip(f"paused at mission time {t0}: too late for this cell")
        # to 2.6 s: the pass of second 2 runs before the event (2.3 s), none after it
        res = observe.advance(sid, observe.Advance(until_kind="mission_time", until_value=2.6))
        assert res["paused"] is True and res["mission_time"] < 3.0, res
        out = launcher.stop(sid)
        assert out["closing_look"] == "looked", out
        log = observe.events(sid, 0, 1000, ["event", "closing_look"])["events"]
    finally:
        try:
            if sid:
                launcher.stop(sid)
        finally:
            scratch.remove(mod["name"])
    soon = [e for e in log if e["k"] == "event" and e["name"] == "HStop Soon"]
    assert [(e["status"], e.get("closing_look")) for e in soon] == [("true", True)], log
    looks = [e for e in log if e["k"] == "closing_look"]
    # the look's own record follows what it found, and is written only when the look ran whole
    # (issue #83 QA WP-1: `checks` reads it as "looked at to the end")
    assert len(looks) == 1 and looks[0]["i"] > soon[0]["i"], log


def test_a_stop_from_gameplay_leaves_the_look_to_the_engine(engine_env, tmp_runtime):
    fs2, fso = engine_env
    mod = scratch.create("stop look test")
    sid = None
    try:
        sid = _launch(fs2, fso, mod)
        wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        wait_hb(sid, lambda h: float(h.get("mission_time") or 0) > 3.0, "mission time 3 s")
        out = launcher.stop(sid)
        assert out["closing_look"].startswith("not needed"), out
        log = observe.events(sid, 0, 1000, ["closing_look", "mission_end"])["events"]
    finally:
        try:
            if sid:
                launcher.stop(sid)
        finally:
            scratch.remove(mod["name"])
    assert [e["k"] for e in log] == ["mission_end"], log    # the engine closed the mission
