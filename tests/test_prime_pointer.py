"""Unit tier for xinput.prime_pointer (issue #62): a game session's engine gets a first mouse move.

A harness session never sees the pointer move unless an agent moves it, and mod scripts that keep
the position only from the On Mouse Moved hook (axui.lua: proBox in tss, Solaris, tvwp) compare
nil and end the session at the first click. The real move is measured in the engine tier
(tests/test_prime_pointer_engine.py) and on Windows in the VM (probe-results section 29); here:
who gets it, with what, and what a failure says.
"""
import subprocess
from types import SimpleNamespace

import pytest

from fsoctl import platform, xinput, xwin
from fsoctl.errors import EXIT_NOT_FOUND, HarnessError
from fsoctl.platform import win_desktop

pytestmark = pytest.mark.pointer_prime


def _sess(**kw):
    """A stand-in session record with the fields prime_pointer reads."""
    base = {"kind": "game", "role": None, "desktop": None, "engine_pid": 4242, "window_pid": None,
            "mission": None, "width": 1280,
            "height": 720, "display": ":9"}
    return SimpleNamespace(**{**base, **kw})


def _linux(monkeypatch):
    """Linux, with _x recorded as (session, args) and the window lookup answered."""
    calls = []
    monkeypatch.setattr(platform, "NAME", "linux")
    monkeypatch.setattr(xinput, "window_id", lambda sess: "0x400001")
    monkeypatch.setattr(xinput, "_x", lambda sess, *args: calls.append((sess, args)) or "")
    return calls


@pytest.mark.parametrize("role", [None, "host", "client"])
def test_linux_warps_into_the_window_then_moves_two_pixels(monkeypatch, role):
    # QA CR-4: a warp first (the real pointer may start outside the window), then a relative
    # move of 2 px (1 px can scale to 0 when the window is larger than the render size, TA-10);
    # multiplayer host and client get it like single player (TA-5); the session's own display
    # (TA-7, MU-1)
    calls = _linux(monkeypatch)
    s = _sess(role=role)
    assert xinput.prime_pointer(s) is None
    assert [c[0] for c in calls] == [s, s]
    assert [c[1] for c in calls] == [
        ("xdotool", "mousemove", "--window", "0x400001", "--", "640", "360"),
        ("xdotool", "mousemove_relative", "--", "2", "0")]


@pytest.mark.parametrize("kw", [{"kind": "qtfred"}, {"role": "standalone"}])
def test_editors_and_standalones_are_left_alone(monkeypatch, kw):
    # qtFRED has no game pointer to prime; a standalone has no window at all
    calls = _linux(monkeypatch)
    assert xinput.prime_pointer(_sess(**kw)) is None
    assert calls == []


def test_a_failed_move_on_linux_is_a_warning_naming_the_issue_and_the_repair(monkeypatch):
    def broken(sess, *args):
        raise HarnessError(EXIT_NOT_FOUND, "xdotool failed: no display")
    _linux(monkeypatch)
    monkeypatch.setattr(xinput, "_x", broken)
    note = xinput.prime_pointer(_sess())
    assert note and note.startswith("pointer:") and "no display" in note and "#62" in note
    assert "you `move` the pointer twice, to two different points" in note   # QA WP-1


def _fake_win_desktop(monkeypatch, accepted: int, seen: list):
    """Windows, with win_desktop's two calls recorded: the desktop and the posted points."""
    monkeypatch.setattr(platform, "NAME", "windows")

    def on_desktop(name, fn):
        seen.append(("desktop", name))
        return fn()
    monkeypatch.setattr(win_desktop, "on_desktop", on_desktop)
    monkeypatch.setattr(win_desktop, "post_mouse_move",
                        lambda pid, points: seen.append(("move", pid, points)) or accepted)


def test_windows_posts_two_moves_inside_the_window_on_the_sessions_desktop(monkeypatch):
    seen = []
    _fake_win_desktop(monkeypatch, 2, seen)
    assert xinput.prime_pointer(_sess(desktop="fso-harness-s1")) is None
    assert seen[0] == ("desktop", "fso-harness-s1")
    _, pid, points = seen[1]
    assert pid == 4242 and len(points) == 2 and points[0] != points[1]   # the second has a delta
    for x, y in points:     # whole client pixels inside the window (MU-2, MU-3); where exactly
        # does not matter, the pointer snaps to where the real cursor maps (QA TA-8)
        assert isinstance(x, int) and isinstance(y, int) and 0 <= x < 1280 and 0 <= y < 720


def test_windows_without_an_engine_pid_asks_about_no_process(monkeypatch):
    # MU-4: 0 matches no window; any other stand-in could be a real process
    seen = []
    _fake_win_desktop(monkeypatch, 0, seen)
    xinput.prime_pointer(_sess(desktop="fso-harness-s1", engine_pid=None))
    assert seen[1][1] == 0


def test_windows_visible_session_is_primed_on_the_users_desktop(monkeypatch):
    # QA WP-4: an unattended --visible session has the same nil pointer; a posted message moves
    # no real pointer, so it gets the same two moves, on the desktop it runs on (None)
    seen = []
    _fake_win_desktop(monkeypatch, 2, seen)
    assert xinput.prime_pointer(_sess(desktop=None)) is None
    assert seen[0] == ("desktop", None) and len(seen[1][2]) == 2


def test_another_system_is_left_alone(monkeypatch):
    seen = []
    _fake_win_desktop(monkeypatch, 2, seen)
    monkeypatch.setattr(platform, "NAME", "macos")
    assert xinput.prime_pointer(_sess()) is None
    assert seen == []


def test_windows_without_a_window_taking_the_move_warns_with_the_relaunch(monkeypatch):
    seen = []
    _fake_win_desktop(monkeypatch, 0, seen)
    note = xinput.prime_pointer(_sess(desktop="fso-harness-s1"))
    assert note == ("pointer: the engine got no first mouse move (no engine window took the "
                    "move); a mod script that keeps the pointer from On Mouse Moved (axui, "
                    "proBox) may read none until a relaunch (#62)")      # MU-5, QA CR-3


def test_windows_desktop_that_cannot_be_opened_is_a_warning(monkeypatch):
    # QA TA-8: the shared except also on the Windows path
    seen = []
    _fake_win_desktop(monkeypatch, 2, seen)

    def gone(name, fn):
        raise OSError("cannot open desktop fso-harness-s1: has the session ended?")
    monkeypatch.setattr(win_desktop, "on_desktop", gone)
    note = xinput.prime_pointer(_sess(desktop="fso-harness-s1"))
    assert note and "has the session ended?" in note and "a relaunch" in note


def test_a_window_lookup_that_hangs_is_a_warning_not_a_failed_launch(monkeypatch):
    # QA FR-1: xwin turns xdotool's timeout into a HarnessError, which prime_pointer reports
    monkeypatch.setattr(platform, "NAME", "linux")

    def hangs(*args, **kw):
        raise subprocess.TimeoutExpired(["xdotool"], 10)
    monkeypatch.setattr(xwin.subprocess, "run", hangs)
    note = xinput.prime_pointer(_sess())
    assert note and note.startswith("pointer:") and f"no answer in {xwin._TIMEOUT} s" in note
