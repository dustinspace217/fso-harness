"""Unit tier for xwin._xdotool, the one way the harness asks X about a session's windows.

Pinned here (a mutation run on issue #62's branch found nothing checked it): it runs xdotool on
the SESSION's display and never the user's (DISPLAY set, WAYLAND_DISPLAY removed), it is bounded,
it never raises on a non-zero exit (callers read the output), and a hang becomes a HarnessError
(issue #62 review FR-1) that callers can turn into a warning or a reply.
"""
import subprocess

import pytest

from fsoctl import xwin
from fsoctl.errors import EXIT_ENGINE, HarnessError


def test_xdotool_runs_on_the_sessions_display_bounded_and_unchecked(monkeypatch):
    seen = {}
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")

    def run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, 1, "out", "err")
    monkeypatch.setattr(xwin.subprocess, "run", run)
    r = xwin._xdotool(":7", "search", "--pid", "42")
    assert r.returncode == 1 and r.stdout == "out"
    assert seen["argv"] == ["xdotool", "search", "--pid", "42"]
    kw = seen["kw"]
    assert kw["env"]["DISPLAY"] == ":7" and "WAYLAND_DISPLAY" not in kw["env"]
    assert kw["capture_output"] is True and kw["text"] is True and kw["check"] is False
    assert kw["timeout"] == xwin._TIMEOUT and xwin._TIMEOUT > 0
    monkeypatch.delenv("WAYLAND_DISPLAY")      # an X-only desktop has none: no error
    assert xwin._xdotool(":7", "search").stdout == "out"


def test_a_hung_xdotool_is_a_harness_error_with_a_hint(monkeypatch):
    def hangs(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(xwin.subprocess, "run", hangs)
    with pytest.raises(HarnessError) as e:
        xwin._xdotool(":7", "getwindowname", "0x1")
    assert e.value.code == EXIT_ENGINE
    assert f"no answer in {xwin._TIMEOUT} s" in e.value.message
    assert e.value.hint == "is the session still running? `fsoctl status <id>`"
