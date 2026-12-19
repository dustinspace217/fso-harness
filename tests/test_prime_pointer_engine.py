"""Engine tier: a game session's engine has seen a mouse move by gameplay (issue #62).

    bounded-run pytest -m engine -p no:xdist tests/test_prime_pointer_engine.py
with FSO_BIN and FS2PATH set. A scratch mod counts the engine's On Mouse Moved hook from Game Init
on, the hook mod scripts such as axui.lua keep their pointer position with; measured before the
fix (2026-12-16): 0 calls by gameplay. WHY a real engine: whether a pointer move becomes an SDL
motion event, and that event runs the hook, is the engine's and SDL's doing.
"""
import functools
from pathlib import Path

import pytest

from fsoctl import display, game, launcher, scratch, xinput
from fsoctl.errors import HarnessError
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
$On Gameplay Start:
[
PRIME_CHECK_AT_START = PRIME_CHECK_MOVES
]
#End
"""


def _moves_by_gameplay(fso, disp: str) -> tuple[int, list]:
    """Launch the test mission with every skip on display `disp` and the counter mod; return the
    On Mouse Moved count when gameplay began (-1 if the snapshot never ran) and the warnings."""
    mod = scratch.create("pointer prime test")
    sid = None
    try:
        Path(mod["dirs"]["tables"], "primecheck-sct.tbm").write_text(_COUNTER, encoding="utf-8")
        r = launcher.launch(LaunchRequest(binary=str(fso), mods=[mod["name"], *MODS],
                                          mission=MISSION, pilot_mode="create", skip_movies=True,
                                          dismiss_popups=True, skip_command_briefing=True,
                                          skip_briefing=True, allow_eval=True, display=disp))
        sid = r["id"]
        wait_hb(sid, lambda h: h.get("state") == "GS_STATE_GAME_PLAY", "GS_STATE_GAME_PLAY")
        # the count when gameplay began: the move must land BEFORE it (QA WP-2: in gameplay a
        # created pilot steers with the mouse, and on Windows relative mode ignores posted moves)
        at_start = game.lua(sid, "return tostring(PRIME_CHECK_AT_START)")["value"]
        return (int(at_start) if at_start != "nil" else -1), r["warnings"]
    finally:
        try:
            if sid:
                launcher.stop(sid)
        finally:
            scratch.remove(mod["name"])


@functools.cache
def _has_mouse_moved_hook(binary: str) -> bool:
    """The hook name as a NUL-delimited string in the engine image (features.HOOKS lists only the
    bridge's own hooks); read once per binary (QA FR-7)."""
    return b"\0On Mouse Moved\0" in Path(binary).read_bytes()


@pytest.fixture(params=["weston", "xvfb"])
def disp(request, engine_env):
    """Both display servers (QA TA-3: the premise "nothing else moves the pointer" is per
    display); Weston only where display.choose would take it (QA FR-2: Xwayland, a render node
    and enough video memory too). Skips a build without the hook the counter uses (an unknown
    addHook name ends the session, TA-6)."""
    if request.param == "weston":
        try:
            display.choose("weston", "real")
        except HarnessError as e:
            pytest.skip(f"weston cannot run here: {e.message}")
    if not _has_mouse_moved_hook(str(engine_env[1])):
        pytest.skip("this build has no On Mouse Moved hook to count with")
    return request.param


def test_the_engine_has_seen_a_mouse_move_by_gameplay(engine_env, tmp_runtime, disp):
    moves, warnings = _moves_by_gameplay(engine_env[1], disp)
    assert not [w for w in warnings if w.startswith("pointer:")], warnings
    assert moves >= 1


def test_without_the_prime_nothing_moves_the_pointer(engine_env, tmp_runtime, disp,
                                                     monkeypatch):
    # the control (QA TA-3): the move above comes from the harness, not from the display
    monkeypatch.setattr(xinput, "prime_pointer", lambda sess: None)
    moves, _ = _moves_by_gameplay(engine_env[1], disp)
    assert moves == 0
