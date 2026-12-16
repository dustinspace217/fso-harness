"""Unit tier for xinput.prime_pointer (issue #62): a game session's engine gets one mouse move.

A harness session never sees the pointer move unless an agent moves it, and mod scripts that keep
the position only from the On Mouse Moved hook (axui.lua: proBox in tss, Solaris, tvwp) compare
nil and end the session at the first click. The real move is measured in the engine tier
(tests/test_prime_pointer_engine.py) and on Windows in the VM probe
(probes/xplat/win_session_input.py); here: who gets it, with what, and what a failure says.
"""
from types import SimpleNamespace

import pytest

from fsoctl import platform, xinput
from fsoctl.platform import win_desktop
from fsoctl.errors import EXIT_NOT_FOUND, HarnessError

pytestmark = pytest.mark.pointer_prime


def _sess(**kw):
    """A stand-in session record with the fields prime_pointer reads."""
    base = {"kind": "game", "role": None, "desktop": None, "engine_pid": 4242, "width": 1280,
            "height": 720, "display": ":9"}
    return SimpleNamespace(**{**base, **kw})


def test_linux_moves_the_pointer_one_pixel_relative(monkeypatch):
    calls = []
    monkeypatch.setattr(platform, "NAME", "linux")
    monkeypatch.setattr(xinput, "_x", lambda sess, *args: calls.append(args) or "")
    assert xinput.prime_pointer(_sess()) is None
    assert calls == [("xdotool", "mousemove_relative", "--", "1", "0")]


@pytest.mark.parametrize("kw", [{"kind": "qtfred"}, {"role": "standalone"}])
def test_editors_and_standalones_are_left_alone(monkeypatch, kw):
    # qtFRED has no game pointer to prime; a standalone has no window at all
    monkeypatch.setattr(platform, "NAME", "linux")
    monkeypatch.setattr(xinput, "_x", lambda sess, *args: pytest.fail("touched the display"))
    assert xinput.prime_pointer(_sess(**kw)) is None


def test_a_failed_move_is_a_warning_naming_the_issue(monkeypatch):
    def broken(sess, *args):
        raise HarnessError(EXIT_NOT_FOUND, "xdotool failed: no display")
    monkeypatch.setattr(platform, "NAME", "linux")
    monkeypatch.setattr(xinput, "_x", broken)
    note = xinput.prime_pointer(_sess())
    assert note and "no display" in note and "#62" in note


def _fake_win_desktop(monkeypatch, found: int, seen: list):
    """Replace win_desktop's two calls; record the desktop and the posted point."""
    def on_desktop(name, fn):
        seen.append(("desktop", name))
        return fn()
    monkeypatch.setattr(win_desktop, "on_desktop", on_desktop)
    monkeypatch.setattr(win_desktop, "post_mouse_move",
                        lambda pid, x, y: seen.append(("move", pid, x, y)) or found)


def test_windows_posts_one_move_on_the_sessions_own_desktop(monkeypatch):
    seen = []
    monkeypatch.setattr(platform, "NAME", "windows")
    _fake_win_desktop(monkeypatch, 1, seen)
    assert xinput.prime_pointer(_sess(desktop="fso-harness-s1")) is None
    assert seen == [("desktop", "fso-harness-s1"), ("move", 4242, 641, 361)]


def test_windows_visible_session_keeps_the_users_pointer(monkeypatch):
    seen = []
    monkeypatch.setattr(platform, "NAME", "windows")
    _fake_win_desktop(monkeypatch, 1, seen)
    assert xinput.prime_pointer(_sess(desktop=None)) is None
    assert seen == []


def test_windows_without_an_engine_window_warns(monkeypatch):
    seen = []
    monkeypatch.setattr(platform, "NAME", "windows")
    _fake_win_desktop(monkeypatch, 0, seen)
    note = xinput.prime_pointer(_sess(desktop="fso-harness-s1"))
    assert note and "no engine window" in note
