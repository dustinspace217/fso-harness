"""Engine tier: the fiction viewer and the skip switches, on a real build (issue #60).

Plays a copy of the test mission with a fiction viewer stage added:
    bounded-run pytest -m engine -p no:xdist tests/test_fiction_engine.py
with FSO_BIN and FS2PATH set. WHY a real engine: which screen follows the fiction viewer is the
engine's decision (fiction_viewer_exit, missionui/fictionviewer.cpp), and the Lua stand-in only
answers what a test tells it to. The stock FS2 missions have no fiction viewer, so each test
writes one into a scratch mod.
"""
from pathlib import Path

import pytest

from fsoctl import launcher, scratch, vp
from fsoctl.launcher import LaunchRequest
from tests.engine_helpers import MISSION, MODS, wait_hb

pytestmark = pytest.mark.engine

# Mission file sections come in a fixed order (missionparse.cpp parse_mission: plot info,
# variables, fiction, command briefings, briefing), so the stage goes just before the command
# briefing section. The text file is looked up in the mod's data/fiction folder.
_FICTION = "#Fiction Viewer\r\n\r\n$File: hfic.txt\r\n\r\n"


def _mission_text(fs2: Path) -> str:
    """The test mission's text, from the game folder's own archives."""
    for archive in sorted(p for p in fs2.iterdir() if p.suffix.lower() == ".vp"):
        for hit in vp.list_files(str(archive), "*" + MISSION)["files"]:
            return vp.read_file(archive, hit["path"]).decode("latin-1")
    pytest.skip(f"{MISSION} is in no .vp archive of {fs2}")


def _fiction_mod(fs2: Path, keep_command_briefing: bool, red_alert: bool = False) -> dict:
    """A scratch mod holding hfic.fs2 (the test mission with a fiction viewer stage) and its
    text. With keep_command_briefing False the command briefing section is cut out, so the
    engine's own Accept would go to the briefing (or, with red_alert, the red alert screen)."""
    text = _mission_text(fs2)
    at = text.index("#Command Briefing")
    if keep_command_briefing:
        text = text[:at] + _FICTION + text[at:]
    else:
        text = text[:at] + _FICTION + text[text.index("#Briefing", at):]
        assert "#Command Briefing" not in text      # QA TA-6: the cut really removed it
    if red_alert:
        # "+Red Alert:" sets the flag after "+Flags:" is read (missionparse.cpp
        # parse_mission_info), so it is the line to change, not a bit in +Flags.
        assert text.count("+Red Alert: 0") == 1
        text = text.replace("+Red Alert: 0", "+Red Alert: 1")
    mod = scratch.create("fiction viewer test")
    Path(mod["dirs"]["missions"], "hfic.fs2").write_bytes(text.encode("latin-1"))
    fiction = Path(mod["path"], "data", "fiction")
    fiction.mkdir(parents=True, exist_ok=True)
    (fiction / "hfic.txt").write_text("A test story for the fiction viewer.\n", encoding="utf-8")
    return mod


def _bridge_lines(sid: str) -> list[str]:
    """The bridge's event log lines without their "frame N STATE: " prefix (bridge_info)."""
    return [e.split(": ", 1)[1] for e in launcher.bridge_info(sid)["events"]]


def _skip_lines(sid: str) -> list[str]:
    """The bridge's "skip fiction viewer: <event> -> <ok>" log lines."""
    return [e for e in _bridge_lines(sid) if e.startswith("skip fiction viewer")]


def _launch(fso: str, mod: dict, **skips) -> str:
    """Start hfic.fs2 from the mod with a created pilot, movies and popups skipped, and the
    given briefing skips; return the session id."""
    r = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                      mission="hfic.fs2", pilot_mode="create",
                                      skip_movies=True, dismiss_popups=True, **skips))
    return r["id"]


def _run(engine_env, keep_command_briefing: bool, skips: dict, check,
         red_alert: bool = False) -> None:
    """Launch, run `check(sid)`, then stop the session and remove the mod whatever happened."""
    fs2, fso = engine_env
    mod = _fiction_mod(Path(fs2), keep_command_briefing, red_alert)
    sid = None
    try:
        sid = _launch(fso, mod, **skips)
        check(sid)
    finally:
        try:
            if sid:
                launcher.stop(sid)
        finally:
            scratch.remove(mod["name"])


def test_every_skip_goes_past_the_fiction_viewer_into_gameplay(engine_env, tmp_runtime):
    def check(sid):
        hb = wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        assert hb["switches"]["skip_command_briefing"] == "done", hb
        # QA TA-6: the path, not only where it ended (the command briefing's own skip sets "done")
        assert _skip_lines(sid) == ["skip fiction viewer: GS_EVENT_CMD_BRIEF -> true"]
    _run(engine_env, True, {"skip_command_briefing": True, "skip_briefing": True}, check)


def test_without_a_command_briefing_the_skip_goes_on_to_the_briefing(engine_env, tmp_runtime):
    # skip_command_briefing alone: the fiction viewer goes, the briefing stays up. With no
    # command briefing in the mission, the event must be the one for the briefing.
    def check(sid):
        hb = wait_hb(sid, lambda h: h.get("state") == "GS_STATE_BRIEFING", "GS_STATE_BRIEFING")
        assert hb["errors"] == 0, hb
        assert hb["switches"]["skip_command_briefing"] == "done", hb
        assert _skip_lines(sid) == ["skip fiction viewer: GS_EVENT_START_BRIEFING -> true"]
    _run(engine_env, False, {"skip_command_briefing": True}, check)


def test_a_red_alert_mission_goes_from_the_fiction_viewer_to_the_red_alert_screen(engine_env,
                                                                                  tmp_runtime):
    # QA TA-7: fiction viewer -> red alert screen (no command briefing) -> gameplay.
    def check(sid):
        hb = wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        assert hb["switches"]["skip_command_briefing"] == "done", hb
        assert hb["switches"]["skip_briefing"] == "done", hb
        assert _skip_lines(sid) == ["skip fiction viewer: GS_EVENT_RED_ALERT -> true"]
        # QA FR-3: the red alert screen was shown and its skip started the mission; the
        # briefing's commit (which also sets skip_briefing "done") never ran
        lines = _bridge_lines(sid)
        assert "skip red alert screen -> true" in lines, lines
        assert not [e for e in lines if e.startswith("skip briefing")], lines
    _run(engine_env, False, {"skip_command_briefing": True, "skip_briefing": True}, check,
         red_alert=True)


def test_a_red_alert_mission_with_a_command_briefing_goes_on_to_the_red_alert_screen(
        engine_env, tmp_runtime):
    # QA FR-7: fiction viewer -> command briefing -> red alert screen (cmd_brief_exit) -> gameplay.
    def check(sid):
        wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        lines = _bridge_lines(sid)
        assert "skip fiction viewer: GS_EVENT_CMD_BRIEF -> true" in lines, lines
        assert "skip command briefing: GS_EVENT_RED_ALERT -> true" in lines, lines
        assert "skip red alert screen -> true" in lines, lines
    _run(engine_env, True, {"skip_command_briefing": True, "skip_briefing": True}, check,
         red_alert=True)


def test_skip_briefing_alone_leaves_the_fiction_viewer_up(engine_env, tmp_runtime):
    def check(sid):
        first = wait_hb(sid, lambda h: h.get("state") == "GS_STATE_FICTION_VIEWER",
                        "GS_STATE_FICTION_VIEWER")
        # stays there for 100 frames counted from its arrival (QA CR-4/TA-2: the frame count
        # starts at engine start, so an absolute threshold could be met already)
        hb = wait_hb(sid, lambda h: h.get("frame", 0) > first["frame"] + 100, "100 more frames",
                     60)
        assert hb["state"] == "GS_STATE_FICTION_VIEWER", hb
        assert _skip_lines(sid) == []
    _run(engine_env, True, {"skip_briefing": True}, check)
