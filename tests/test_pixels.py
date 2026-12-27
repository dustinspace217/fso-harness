"""launch --renderdoc, capture_frame, explain_pixel; RenderDoc and explain-pixel are replaced."""

import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from fsoctl import launcher, pixels, platform, record, session, xinput
from fsoctl.errors import (
    EXIT_ENGINE,
    EXIT_FAILED,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    HarnessError,
)

pytestmark = pytest.mark.skipif(
    platform.NAME == "windows",
    reason="refused there (test_pixels_refused.py), and the stand-in programs are scripts",
)

SID = "s1234567a"


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Returns program(name, body): puts a Python script called `name` first on PATH."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv(pixels.TOOL_VAR, raising=False)

    def install(name, body):
        path = folder / name
        path.write_text(f"#!/usr/bin/env python3\nimport json, os, subprocess, sys, time\n{body}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    return install


@pytest.fixture
def running(monkeypatch, program):
    """A session with RenderDoc attached; keys pressed are collected in .keys."""
    seen = NS(keys=[], sess=NS(id=SID, switches={"renderdoc": True}), on_key=lambda: None)
    monkeypatch.setattr(launcher, "require_running", lambda _sid: seen.sess)

    def press(_sid, names, hold_ms=0):
        seen.keys.append((names, hold_ms))
        seen.on_key()

    monkeypatch.setattr(xinput, "keys", press)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    return seen


def code(call, *args, **kw):
    with pytest.raises(HarnessError) as e:
        call(*args, **kw)
    return e.value.code


@pytest.mark.parametrize(
    ("kind", "renderer", "role", "network", "want"),
    [
        ("game", "vulkan", None, None, None),
        ("game", "vulkan", "host", "real", None),
        ("game", "opengl", None, None, EXIT_USAGE),
        ("qtfred", "vulkan", None, None, EXIT_USAGE),
        ("game", "vulkan", "standalone", None, EXIT_USAGE),
        ("game", "vulkan", None, "sandbox", EXIT_USAGE),
    ],
)
def test_launch_option_is_refused_where_it_cannot_work(  # noqa: PLR0913, PLR0917
    program, kind, renderer, role, network, want
):
    program("renderdoccmd", "")
    if want is None:
        pixels.check_request(kind, renderer, role, network)
    else:
        assert code(pixels.check_request, kind, renderer, role, network) == want


def test_launch_option_names_a_missing_renderdoc(program, monkeypatch):
    monkeypatch.setattr(pixels.shutil, "which", lambda _n: None)
    assert code(pixels.check_request, "game", "vulkan", None, None) == EXIT_NOT_FOUND


HOOK = """
if '--opt-capture-callstacks-only-actions' not in sys.argv: sys.exit(1)
env = {**os.environ, 'ENABLE_VULKAN_RENDERDOC_CAPTURE': '1', 'RENDERDOC_CAPOPTS': 'abab',
       'RENDERDOC_ORIGPRELOAD': '', 'RENDERDOC_DEBUG_LOG_FILE': '/x',
       'RENDERDOC_CAPFILE': sys.argv[sys.argv.index('--capture-file') + 1]}
print('Launching ...', flush=True)
subprocess.run(sys.argv[-3:], env=env)
"""


def test_asks_the_installed_renderdoc_how_to_attach(program):
    program("renderdoccmd", HOOK)
    env = pixels.run_env(NS(id=SID, switches={"renderdoc": True}))
    assert env == {
        "ENABLE_VULKAN_RENDERDOC_CAPTURE": "1",
        "RENDERDOC_CAPOPTS": "abab",
        "RENDERDOC_CAPFILE": str(pixels.captures_dir() / SID),
    }


def test_a_session_without_the_option_gets_nothing():
    assert pixels.run_env(NS(id=SID, switches={})) == {}


@pytest.mark.parametrize("said", ["sorry", "HOOK{broken", "HOOK{}"])
def test_a_renderdoc_that_says_nothing_useful_fails_the_launch(program, said):
    program("renderdoccmd", f"print({said!r})")
    assert code(pixels.hook_env, SID) == EXIT_FAILED


def test_capture_presses_the_key_and_returns_the_new_file(running):
    (pixels.captures_dir() / f"{SID}_frame1.rdc").write_bytes(b"old")
    new = pixels.captures_dir() / f"{SID}_frame2.rdc"
    running.on_key = lambda: new.write_bytes(b"12345")
    assert pixels.capture_frame(SID) == {"capture": str(new), "bytes": 5, "removed": []}
    assert running.keys == [(["F12"], pixels.CAPTURE_HOLD_MS)]


def test_capture_waits_until_the_file_stops_growing(running, monkeypatch):
    new = pixels.captures_dir() / f"{SID}_frame2.rdc"
    running.on_key = lambda: new.write_bytes(b"")
    left = [b"a", b"b", b"c"]
    monkeypatch.setattr(
        time, "sleep", lambda _s: left and new.write_bytes(new.read_bytes() + left.pop())
    )
    assert pixels.capture_frame(SID)["bytes"] == 3


def test_capture_needs_the_launch_option(running):
    running.sess.switches = {}
    assert code(pixels.capture_frame, SID) == EXIT_REFUSED
    assert running.keys == []


def test_capture_gives_up(running):
    assert code(pixels.capture_frame, SID, timeout=0.05) == EXIT_TIMEOUT


def test_capture_says_when_the_engine_died(running, monkeypatch):
    looks = [running.sess]

    def alive(_sid):
        if looks:
            return looks.pop()
        raise HarnessError(EXIT_ENGINE, "gone", "")

    monkeypatch.setattr(launcher, "require_running", alive)
    assert code(pixels.capture_frame, SID) == EXIT_ENGINE


def test_only_our_oldest_captures_are_removed(running):
    folder = pixels.captures_dir()
    for i in range(pixels.KEEP_CAPTURES + 2):
        f = folder / f"s0000000{i % 10}_frame{i}.rdc"
        assert pixels._CAPTURE.fullmatch(f.name)
        f.write_bytes(b"x")
        os.utime(f, (i, i))
    for name in ("my own.rdc", "starfield_bug.rdc"):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (0, 0))
    running.on_key = lambda: (folder / f"{SID}_frame99.rdc").write_bytes(b"new")
    assert sorted(pixels.capture_frame(SID)["removed"]) == [
        "s00000000_frame0.rdc",
        "s00000001_frame1.rdc",
        "s00000002_frame2.rdc",
    ]
    assert (folder / "my own.rdc").exists()
    assert (folder / "starfield_bug.rdc").exists()


def test_a_capture_that_vanishes_during_the_clean_up_is_no_error(running, monkeypatch):
    folder = pixels.captures_dir()
    (folder / "s00000001_frame1.rdc").symlink_to(folder / "gone")
    running.on_key = lambda: (folder / f"{SID}_frame99.rdc").write_bytes(b"new")
    assert pixels.capture_frame(SID)["bytes"] == 3


def test_pictures_are_ours_and_do_not_pile_up(program, capture):
    """Beside the caller's bug.rdc there may be the caller's bug.png."""
    program("explain-pixel", ANSWER)
    mine = Path(capture).with_suffix(".png")
    mine.write_bytes(b"mine")
    for i in range(pixels.KEEP_CAPTURES + 3):
        (pixels.captures_dir() / f"old{i}.explained.png").write_bytes(b"x")
    pixels.explain_pixel(capture, [3, 4])
    assert mine.read_bytes() == b"mine"
    assert len(list(pixels.captures_dir().glob("*.explained.png"))) == pixels.KEEP_CAPTURES


@pytest.mark.parametrize(("switches", "renderer", "want"), [
    ({"renderdoc": True}, None, True), ({"renderdoc": True}, "opengl", False), ({}, None, False),
])
def test_a_replay_keeps_renderdoc_where_it_can(monkeypatch, tmp_path, switches, renderer, want):
    monkeypatch.setattr(record, "_refuse_unreplayable", lambda _s: None)
    monkeypatch.setattr(session, "prefs_dir", lambda _s: tmp_path)
    sess = session.Session(
        id=SID, kind="game", binary="/b", fs2path="/f", mods=[], mission=None, renderer="vulkan",
        width=1, height=1, switches=switches, allow_eval=False, extra_args=[], scope="s",
    )
    assert record.launch_request_for(sess, renderer=renderer).renderdoc is want


ANSWER = """
pixel = {'pixel': [3, 4], 'text': 'why', 'steps': [1], 'argv': sys.argv[1:]}
json.dump({'ok': True, 'notes': ['n'], 'pixels': [pixel]}, sys.stdout)
"""


@pytest.fixture
def capture(tmp_path):
    (tmp_path / "a.rdc").write_bytes(b"x")
    return str(tmp_path / "a.rdc")


def test_explain_returns_the_words_and_the_picture(program, capture):
    program("explain-pixel", ANSWER)
    assert pixels.explain_pixel(capture, [3, 4]) == {
        "capture": capture,
        "picture": str(pixels.captures_dir() / "a.explained.png"),
        "pixels": [{"pixel": [3, 4], "text": "why"}],
        "notes": ["n"],
    }
    argv = pixels.explain_pixel(capture, [-3, 4], full=True)["pixels"][0]["argv"]
    assert argv[-3:] == ["--", "-3", "4"]


def test_explain_uses_the_named_tool(program, capture, monkeypatch):
    monkeypatch.setenv(pixels.TOOL_VAR, str(program("mine", ANSWER)))
    assert pixels.explain_pixel(capture, [3, 4])["pixels"]


@pytest.mark.parametrize(
    ("body", "want"),
    [
        ("print(json.dumps({'ok': False, 'error': 'bad'}))", EXIT_FAILED),
        ("print('Traceback')", EXIT_FAILED),
        ("", EXIT_FAILED),
    ],
)
def test_explain_reports_a_failed_tool(program, capture, body, want):
    program("explain-pixel", body)
    assert code(pixels.explain_pixel, capture, [3, 4]) == want


def test_explain_refuses_what_it_can_see_is_wrong(program, capture, monkeypatch):
    program("explain-pixel", ANSWER)
    assert code(pixels.explain_pixel, capture, [1, 2, 3]) == EXIT_USAGE
    assert code(pixels.explain_pixel, capture + "x", [1, 2]) == EXIT_NOT_FOUND
    monkeypatch.setenv(pixels.TOOL_VAR, "no-such-tool")
    assert code(pixels.explain_pixel, capture, [1, 2]) == EXIT_NOT_FOUND


def test_a_refused_pixel_keeps_its_reason(program, capture):
    program(
        "explain-pixel",
        "p = {'pixel': [1, 2], 'error': 'outside', 'text': 't'}\n"
        "print(json.dumps({'ok': True, 'pixels': [p]})); sys.exit(1)",
    )
    assert pixels.explain_pixel(capture, [1, 2])["pixels"] == [
        {"pixel": [1, 2], "text": "t", "error": "outside"}
    ]


def test_the_switch_reaches_the_record_and_not_the_bridge():
    assert "renderdoc" in launcher._HOST_ONLY_SWITCHES
    assert launcher._bridge_switches({"renderdoc": True, "seed": 1}) == {"seed": 1}


def test_json_reply_is_plain(program, capture):
    program("explain-pixel", ANSWER)
    json.dumps(pixels.explain_pixel(capture, []))


def test_an_older_picture_does_not_pass_for_this_captures(program, capture):
    program("explain-pixel", ANSWER)
    old = pixels.captures_dir() / "a.explained.png"
    old.write_bytes(b"old")
    pixels.explain_pixel(capture, [3, 4])
    assert not old.exists()
