"""Engine tier: a game session's engine has seen a mouse move by gameplay (issue #62).

    bounded-run pytest -m engine -p no:xdist tests/test_prime_pointer_engine.py
with FSO_BIN and FS2PATH set. A scratch mod counts the engine's On Mouse Moved hook from Game Init
on, the hook mod scripts such as axui.lua keep their pointer position with; measured before the
fix (2026-12-16): 0 calls by gameplay. WHY a real engine: whether a pointer move becomes an SDL
motion event, and that event runs the hook, is the engine's and SDL's doing.
"""
from pathlib import Path

import pytest

from fsoctl import game, launcher, scratch
from fsoctl.launcher import LaunchRequest
from tests.engine_helpers import MISSION, MODS, wait_hb

pytestmark = pytest.mark.engine

_COUNTER = """#Conditional Hooks
$Application: FS2_Open
$On Game Init:
[
PRIME_CHECK_MOVES = 0
engine.addHook("On Mouse Moved", function() PRIME_CHECK_MOVES = PRIME_CHECK_MOVES + 1 end)
]
#End
"""


def test_the_engine_has_seen_a_mouse_move_by_gameplay(engine_env, tmp_runtime):
    _fs2, fso = engine_env
    mod = scratch.create("pointer prime test")
    sid = None
    try:
        Path(mod["dirs"]["tables"], "primecheck-sct.tbm").write_text(_COUNTER, encoding="utf-8")
        r = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                          mission=MISSION, pilot_mode="create", skip_movies=True,
                                          dismiss_popups=True, skip_command_briefing=True,
                                          skip_briefing=True, allow_eval=True))
        sid = r["id"]
        assert not [w for w in r["warnings"] if w.startswith("pointer:")], r["warnings"]
        wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        moves = int(game.lua(sid, "return PRIME_CHECK_MOVES")["value"])
    finally:
        try:
            if sid:
                launcher.stop(sid)
        finally:
            scratch.remove(mod["name"])
    assert moves >= 1
