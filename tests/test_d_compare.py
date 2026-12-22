"""Group D fix-wave tests for compare's verdict (QA SF-12, TA-9)."""
import argparse
import json
import shutil
import subprocess

import pytest

from fsoctl import compare, features, paths, scenario, session, xinput
from fsoctl.errors import (
    EXIT_ENGINE,
    EXIT_LAUNCH,
    EXIT_REFUSED,
    EXIT_TIMEOUT,
    HarnessError,
)


def _state(goals=("G",), events=("E",), truncated=False):
    """A state snapshot with one ship and the named goals/events."""
    st = {"state": "GS_STATE_GAME_PLAY",
          "ships": [{"name": "Alpha 1", "pos": [0, 0, 0], "hull_pct": 100.0}],
          "goals": [{"name": g, "status": "incomplete"} for g in goals],
          "events": [{"name": e, "status": "pending"} for e in events]}
    st["ships_truncated"] = truncated
    st["goals_truncated"] = st["events_truncated"] = False
    return st


def _run(sid, **snaps):
    """A finished run as _run_once returns it: {label: {"state", "screenshot"}}."""
    return {"id": sid, "renderer": "opengl",
            "snapshots": {label: {"state": st, "screenshot": f"/x/{sid}-{label}.png"}
                          for label, st in snaps.items()}}


@pytest.fixture
def fake_runs(tmp_runtime, monkeypatch):
    """Patch the two engine runs and the image diff; return a setter for runs and image error."""
    sb = session.new_session(kind="game", binary="/bin/true", fs2path="/tmp", mods=[],
                             mission=None, renderer="opengl", width=1, height=1, switches={},
                             allow_eval=False, extra_args=[])
    box = {"runs": [], "mae": 0.0, "launches": []}

    def run_once(binary, launch, steps, renderer):
        box["launches"].append(launch)
        return box["runs"].pop(0)
    monkeypatch.setattr(compare, "_run_once", run_once)
    monkeypatch.setattr(compare.programs, "find", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(compare, "diff_images",
                        lambda a, b, out: {"mean_abs_diff": box["mae"], "diff_image": out})

    def set_runs(a_snaps: dict, b_snaps: dict, mae: float = 0.0):
        box["runs"] = [_run("sa000000", **a_snaps), _run(sb.id, **b_snaps)]
        box["mae"] = mae
    set_runs.launches = box["launches"]
    return set_runs


def _compare():
    return compare.compare("/a", "/b", {}, [{"snapshot": "t"}])


def test_identical_runs_are_identical(fake_runs):
    fake_runs({"t": _state()}, {"t": _state()})
    r = _compare()
    assert r["identical_within_tolerance"] is True and r["states_identical"] is True
    assert r["not_identical_because"] == []


def test_no_snapshots_is_not_identical(fake_runs):
    fake_runs({}, {})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert any("no snapshot" in x for x in r["not_identical_because"])


def test_mismatched_snapshot_labels_are_not_identical(fake_runs):
    fake_runs({"t": _state(), "u": _state()}, {"t": _state()})
    r = _compare()
    assert r["identical_within_tolerance"] is False
    assert r["only_in_a"] == ["u"] and r["only_in_b"] == []
    assert r["states_identical"] is False
    assert any(x.startswith("snapshot labels differ") for x in r["not_identical_because"])


@pytest.mark.parametrize("key", ["goals", "events"])
def test_goal_or_event_in_one_run_only_is_a_difference(fake_runs, key):
    # Explicit keywords (not **{key: ...}) so a type checker sees no tuple reaching `truncated`.
    a = _state(goals=("X", "Y")) if key == "goals" else _state(events=("X", "Y"))
    b = _state(goals=("X",)) if key == "goals" else _state(events=("X",))
    fake_runs({"t": a}, {"t": b})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    kind = "goal" if key == "goals" else "event"
    assert {"kind": "only_in_a", "of": kind, "name": "Y"} in r["snapshots"]["t"]["state_diffs"]
    assert "t: 1 state difference(s)" in r["not_identical_because"]


def test_truncated_ship_list_is_not_identical(fake_runs):
    fake_runs({"t": _state(truncated=True)}, {"t": _state(truncated=True)})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert any("truncated" in x for x in r["not_identical_because"])


@pytest.mark.parametrize("which,word", [("goals", "goal"), ("events", "event")])
def test_a_truncated_goal_or_event_list_is_not_identical(fake_runs, which, word):
    # issue #33: a list cut at the bridge's limit cannot prove the two runs agree past the cut
    a = _state()
    a[f"{which}_truncated"] = True
    fake_runs({"t": a}, {"t": _state()})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert r["snapshots"]["t"][f"{which}_truncated"] is True
    assert (f"t: {word} list truncated by the bridge, {which} not fully compared (compare reads "
            f"at most 1000 entries of a list; to see the rest, launch each build and read on "
            f"with `state --offset 1000`)") in r["not_identical_because"]


@pytest.mark.parametrize("which", ["goals", "events"])
def test_a_goal_or_event_list_without_the_flag_is_not_certified(fake_runs, which):
    a = _state()
    del a[f"{which}_truncated"]
    fake_runs({"t": a}, {"t": _state()})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert r["snapshots"]["t"][f"{which}_truncated"] is None
    assert [x for x in r["not_identical_because"] if "unknown" in x] == [
        f"t: unknown whether the {which[:-1]} list is complete (the state has no "
        f"*_truncated flag for them: it was taken outside a mission, or by an older bridge)"]


def test_a_snapshot_taken_outside_a_mission_gets_one_line_not_three(fake_runs):
    # the bridge's state reply has no lists and no flags there (it returns before them)
    a = {"state": "GS_STATE_MAIN_MENU", "ships": [], "goals": [], "events": []}
    fake_runs({"t": a}, {"t": dict(a)})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert [x for x in r["not_identical_because"] if "unknown" in x] == [
        "t: unknown whether the ship, goal, event lists are complete (the state has no "
        "*_truncated flag for them: it was taken outside a mission, or by an older bridge)"]


def test_a_snapshot_asks_for_the_largest_slice_in_one_call(monkeypatch):
    # compare cannot read on from a cut list, so its snapshots take all the command gives
    asked = []
    monkeypatch.setattr(scenario.game, "state",
                        lambda sid, **kw: asked.append((sid, kw)) or {"state": "x"})
    monkeypatch.setattr(scenario.xinput, "screenshot", lambda sid: {"path": "/x/s.png"})
    snaps = scenario.run("s1", [{"snapshot": "t"}])
    assert asked == [("s1", {"limit": 1000})]
    assert snaps == {"t": {"state": {"state": "x"}, "screenshot": "/x/s.png"}}


def test_image_difference_over_tolerance_is_not_identical(fake_runs):
    fake_runs({"t": _state()}, {"t": _state()}, mae=0.02)
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is True
    assert r["not_identical_because"] == ["t: image differs by 0.0200 (tolerance 0.01)"]


def test_image_difference_within_tolerance_is_identical(fake_runs):
    fake_runs({"t": _state()}, {"t": _state()}, mae=0.01)   # the default tolerance, inclusive
    assert _compare()["identical_within_tolerance"] is True


def test_unreadable_hull_or_position_does_not_crash_the_diff():
    # The bridge reports unreadable fields as null (QA SF-15); a null vs a number is a difference.
    a = _state()
    b = _state()
    b["ships"][0]["hull_pct"] = None
    b["ships"][0]["pos"] = None
    kinds = sorted(d["kind"] for d in compare.diff_states(a, b))
    assert kinds == ["hull", "position"]
    # nothing can be said when neither run could read it: no difference, and not "identical"
    assert compare.diff_states(b, b) == [
        {"kind": "unread", "of": "position", "name": "Alpha 1"},
        {"kind": "unread", "of": "hull", "name": "Alpha 1"}]


def test_a_ship_neither_run_could_read_is_not_identical(fake_runs):
    a, b = _state(), _state()
    a["ships"][0]["hull_pct"] = b["ships"][0]["hull_pct"] = None
    fake_runs({"t": a}, {"t": b})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert len(r["not_identical_because"]) == 1
    assert r["not_identical_because"][0].startswith("t: not compared, Alpha 1:"), r


def test_ship_list_without_a_truncation_flag_is_not_certified(fake_runs):
    # An older bridge (before SF-15) sends no ships_truncated: unknown, so never "identical".
    a, b = _state(), _state()
    del a["ships_truncated"]
    fake_runs({"t": a}, {"t": b})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert r["snapshots"]["t"]["ships_truncated"] is None
    assert any("unknown" in x for x in r["not_identical_because"])


def test_a_machine_without_imagemagick_is_refused_before_any_session_starts(fake_runs,
                                                                           monkeypatch):
    # Seen on Windows (2026-11-17), where ImageMagick is not part of the system: both
    # sessions ran, and only then the picture comparison failed with a bare
    # FileNotFoundError. The check now comes first, on every OS.
    monkeypatch.setattr(compare.programs, "find", lambda name: None)
    started = []
    monkeypatch.setattr(compare, "_run_once", lambda *a: started.append(a))
    for call in (_compare, lambda: compare.renderer_compare("/a", {}, [{"snapshot": "t"}])):
        with pytest.raises(HarnessError) as e:
            call()
        assert e.value.code == EXIT_LAUNCH and "ImageMagick" in e.value.message
        assert "magick" in e.value.hint
    assert started == []


def test_with_imagemagick_present_the_runs_start(fake_runs, monkeypatch):
    monkeypatch.setattr(compare.programs, "find", lambda name: f"/usr/bin/{name}")
    fake_runs({"t": {}}, {"t": {}})
    assert _compare()["a"] == "sa000000"


def test_the_program_looked_for_is_magick(fake_runs, monkeypatch):
    # QA Plan B, MU-3: any other name on PATH is not ImageMagick
    monkeypatch.setattr(compare.programs, "find",
                        lambda name: "/usr/bin/magick" if name == "magick" else None)
    compare._need_magick()
    monkeypatch.setattr(compare.programs, "find",
                        lambda name: None if name == "magick" else f"/usr/bin/{name}")
    with pytest.raises(HarnessError):
        compare._need_magick()


def test_on_windows_imagemagick_is_started_by_the_full_path_it_was_found_at(monkeypatch):
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return compare.subprocess.CompletedProcess(argv, 0, "", "0 (0)")
    monkeypatch.setattr(compare.subprocess, "run", run)
    monkeypatch.setattr(compare.programs, "find", lambda name: rf"C:\tools\{name}.exe")
    monkeypatch.setattr(compare, "_png_size", lambda path: None)        # no such files here
    monkeypatch.setattr(compare.platform, "NAME", "windows")
    compare.diff_images("a.png", "b.png", "d.png")
    assert seen[0][0] == r"C:\tools\magick.exe"
    monkeypatch.setattr(compare.platform, "NAME", "linux")
    compare.diff_images("a.png", "b.png", "d.png")
    assert seen[1][0] == "magick"                       # the plain name, as before


def test_runs_on_different_displays_are_not_identical():
    # QA CR-1: Weston (GPU) and Xvfb (software) pixels differ for the same build, so a pair of
    # runs that landed on different displays must not read as a build difference or a match.
    a = {**_run("sa000000", t=_state()), "display_server": "weston"}
    b = {**_run("sb000000", t=_state()), "display_server": "xvfb"}
    r = compare._verdict(a, b, {}, compare._DEFAULT_TOL)
    assert any("different displays (a: weston, b: xvfb)" in x for x in r["not_identical_because"])
    same = compare._verdict(a, {**b, "display_server": "weston"}, {}, compare._DEFAULT_TOL)
    assert not any("different displays" in x for x in same["not_identical_because"])


def test_compare_runs_default_to_xvfb(monkeypatch):
    seen = []
    monkeypatch.setattr(compare.platform, "NAME", "linux")       # the pin is Linux-only
    monkeypatch.setattr(compare.launcher, "launch",
                        lambda req: seen.append(req.display) or {"id": "s1", "renderer": "opengl",
                                                                 "display_server": "xvfb",
                                                                 "warnings": ["w"]})
    monkeypatch.setattr(compare.scenario, "run", lambda sid, steps: {"t": "snap"})
    monkeypatch.setattr(compare.launcher, "stop", lambda sid: None)
    assert compare._run_once("/a", {}, [], "opengl") == {
        "id": "s1", "renderer": "opengl", "display_server": "xvfb", "repeatability": None,
        "warnings": ["w"], "snapshots": {"t": "snap"}, "step_outcome": None}
    compare._run_once("/a", {"display": "auto"}, [], "opengl")
    monkeypatch.setattr(compare.platform, "NAME", "windows")     # QA XFA-1/XFK-1
    compare._run_once("/a", {}, [], "opengl")
    assert seen == ["xvfb", "auto", "auto"]


def test_a_failed_run_still_says_what_its_launch_warned_about(monkeypatch):
    # issue #31: the warnings went down with the reply, though they help most then.
    def fails(sid, steps):
        raise HarnessError(EXIT_TIMEOUT, "goal not met", "wait longer", {"last": 3})
    stopped, told = [], iter([["seed 7 was not passed"], []])
    monkeypatch.setattr(compare.launcher, "launch", lambda req: {"id": "s1", "renderer": "opengl",
                                                                 "warnings": next(told)})
    monkeypatch.setattr(compare.scenario, "run", fails)
    monkeypatch.setattr(compare.launcher, "stop", stopped.append)
    for want in ({"launch_warnings": ["seed 7 was not passed"]}, {}):
        with pytest.raises(HarnessError, match="goal not met") as e:
            compare._run_once("/a", {}, [], "opengl")
        assert e.value.details == {"last": 3, "id": "s1", **want}
    assert stopped == ["s1", "s1"]


def test_a_failed_comparison_names_the_run_and_keeps_the_other_ones_warnings(fake_runs,
                                                                             monkeypatch):
    # QA FW-1: when the second run failed, what the first one's launch had said was lost.
    through = compare._run_once

    def once(binary, launch, steps, renderer):
        if renderer == "vulkan" or binary == "/b":
            raise HarnessError(EXIT_TIMEOUT, "goal not met",
                               details={"id": "s2", "launch_warnings": ["software"]})
        return {**_run("s1", t=_state()), "warnings": ["seed 7 was not passed"]}
    monkeypatch.setattr(compare, "_run_once", once)
    with pytest.raises(HarnessError) as e:
        compare.compare("/a", "/b", {}, [{"snapshot": "t"}])
    assert e.value.details == {"id": "s2", "run": "b", "launch_warnings": [
        "a: seed 7 was not passed", "b: software"], "finished": {"a": "s1"}}
    with pytest.raises(HarnessError) as e:
        compare.renderer_compare("/a", {}, [{"snapshot": "t"}])
    assert e.value.details["run"] == "vulkan"
    assert e.value.details["launch_warnings"][0] == "opengl: seed 7 was not passed"
    with pytest.raises(HarnessError) as e:
        compare.compare("/b", "/a", {}, [{"snapshot": "t"}])
    assert e.value.details == {"id": "s2", "run": "a", "launch_warnings": ["a: software"]}

    def broken(*a):
        raise HarnessError(EXIT_LAUNCH, "magick compare failed")
    monkeypatch.setattr(compare, "diff_images", broken)
    for warned, want in ((["w"], {"launch_warnings": ["a: w", "b: w"]}), ([], {})):
        fake_runs({"t": _state()}, {"t": _state()})                           # both runs through
        monkeypatch.setattr(compare, "_run_once",
                            lambda *a, warned=warned: {**through(*a), "warnings": warned})
        with pytest.raises(HarnessError, match="magick compare failed") as e:
            _compare()
        assert set(e.value.details.pop("finished")) == {"a", "b"}   # their ids (issue #93)
        assert e.value.details == want


def test_a_stop_that_fails_names_the_session_and_its_warnings(monkeypatch):
    def stuck(sid):
        raise HarnessError(EXIT_TIMEOUT, "still running")
    monkeypatch.setattr(compare.launcher, "launch", lambda req: {"id": "s1", "renderer": "opengl",
                                                                 "warnings": ["w"]})
    monkeypatch.setattr(compare.scenario, "run", lambda sid, steps: {})
    monkeypatch.setattr(compare.launcher, "stop", stuck)
    with pytest.raises(HarnessError, match="still running") as e:
        compare._run_once("/a", {}, [], "opengl")
    assert e.value.details == {"id": "s1", "launch_warnings": ["w"]}


def _png(path, width, height) -> str:
    """Write the start of a PNG of that size (all that is read of it); return its path."""
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR"
                     + width.to_bytes(4, "big") + height.to_bytes(4, "big"))
    return str(path)


def test_pictures_of_different_sizes_are_not_compared(tmp_path, monkeypatch):
    # ImageMagick 7 compares only the part both have, and gave 0 (2026-12-22)
    ran = []
    monkeypatch.setattr(compare, "_magick", lambda: "magick")
    monkeypatch.setattr(compare.subprocess, "run", lambda argv, **kw: ran.append(argv)
                        or subprocess.CompletedProcess(argv, 0, "", "0 (0)"))
    a, b, c, d = (_png(tmp_path / n, *size) for n, size in (
        ("a.png", (640, 480)), ("b.png", (320, 480)), ("c.png", (640, 300)), ("d.png", (640, 480))))
    for other, size in ((b, (320, 480)), (c, (640, 300))):
        assert compare.diff_images(a, other, "o.png") == {
            "mean_abs_diff": None, "diff_image": None, "sizes": [(640, 480), size]}
    assert ran == []
    assert compare.diff_images(a, d, "o.png") == {"mean_abs_diff": 0.0, "diff_image": "o.png"}
    # what is no PNG or is cut short is ImageMagick's to judge; what cannot be opened is an error
    (tmp_path / "x.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "y.png").write_bytes(b"GIF89a" + bytes(40))
    for bad in ("x.png", "y.png"):
        compare.diff_images(a, str(tmp_path / bad), "o.png")
    assert len(ran) == 3
    with pytest.raises(FileNotFoundError):
        compare.diff_images(a, str(tmp_path / "none.png"), "o.png")
    assert len(ran) == 3


def test_how_imagemagick_is_called_and_what_its_exit_codes_mean(monkeypatch):
    calls, ends = [], [(0, "0 (0)"), (1, "13107 (0.2)"), (2, " " + "x" * 300)]

    def run(argv, **kw):
        calls.append((argv, kw))
        code, said = ends.pop(0)
        return subprocess.CompletedProcess(argv, code, "", said)
    monkeypatch.setattr(compare.subprocess, "run", run)
    monkeypatch.setattr(compare, "_magick", lambda: "magick")
    monkeypatch.setattr(compare, "_png_size", lambda path: None)        # no such files here
    assert compare.diff_images("a.png", "b.png", "o.png")["mean_abs_diff"] == 0.0
    assert compare.diff_images("a.png", "b.png", "o.png")["mean_abs_diff"] == 0.2   # 1: they differ
    with pytest.raises(HarnessError) as e:
        compare.diff_images("a.png", "b.png", "o.png")
    assert (e.value.code, e.value.message) == (EXIT_LAUNCH, "magick compare failed: " + "x" * 200)
    assert e.value.hint == "the screenshots are a.png and b.png"
    assert calls == [(["magick", "compare", "-metric", "MAE", "a.png", "b.png", "o.png"],
                      {"capture_output": True, "text": True, "timeout": compare._MAGICK_TIMEOUT,
                       "check": False})] * 3


@pytest.mark.skipif(shutil.which("magick") is None, reason="needs ImageMagick 7")
def test_real_pictures(tmp_path):
    def draw(name, size, grey):
        path = str(tmp_path / name)
        subprocess.run(["magick", "-size", size, f"xc:gray({grey}%)", path], check=True)
        return path
    a, lighter, half = draw("a.png", "8x6", 40), draw("b.png", "8x6", 60), draw("c.png", "4x6", 40)
    out = str(tmp_path / "o.png")
    assert compare.diff_images(a, a, out)["mean_abs_diff"] == 0
    assert compare.diff_images(a, lighter, out)["mean_abs_diff"] == pytest.approx(0.2, abs=0.01)
    assert compare._png_size(out) == (8, 6)
    assert compare.diff_images(a, half, out)["sizes"] == [(8, 6), (4, 6)]


def test_a_difference_in_size_is_said_and_is_never_identical(fake_runs, monkeypatch):
    monkeypatch.setattr(compare, "diff_images", lambda a, b, out: {
        "mean_abs_diff": None, "diff_image": None, "sizes": [(640, 480), (320, 480)]})
    said = "t: the screenshots differ in size (640x480 and 320x480), so they were not compared"
    fake_runs({"t": _state()}, {"t": _state()})
    r = _compare()
    assert r["identical_within_tolerance"] is False and r["states_identical"] is True
    assert r["not_identical_because"] == [said]
    fake_runs({"t": _state()}, {"t": _state()})
    r = compare.renderer_compare("/a", {}, [{"snapshot": "t"}])
    assert r["warnings"] == [said]


def test_a_helper_program_that_hangs_is_a_harness_error(tmp_runtime, monkeypatch):
    # QA FX-1: a bare TimeoutExpired went past every place that adds the session and its warnings.
    def hangs(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 5)
    monkeypatch.setattr(subprocess, "run", hangs)
    monkeypatch.setattr(compare, "_png_size", lambda path: None)        # no such files here
    monkeypatch.setattr(compare, "_magick", lambda: "magick")
    with pytest.raises(HarnessError, match="magick compare gave no answer in") as e:
        compare.diff_images("a.png", "b.png", "d.png")
    assert e.value.code == EXIT_ENGINE and "a.png and b.png" in e.value.hint
    sess = session.new_session(kind="game", binary="/b", fs2path="/tmp", mods=[], mission=None,
                               renderer="opengl", width=1, height=1, switches={},
                               allow_eval=False, extra_args=[])
    with pytest.raises(HarnessError, match="xdotool gave no answer in") as e:
        xinput._x(sess, "xdotool", "key", "a")
    assert e.value.code == EXIT_ENGINE


def test_renderer_compare_reports_different_displays(fake_runs):
    # QA XFA-6: renderer_compare never read the displays. Two renderers' pictures always differ a
    # little, so a difference in the picture itself is no warning.
    fake_runs({"t": _state()}, {"t": _state()}, mae=0.5)
    r = compare.renderer_compare("/a", {}, [{"snapshot": "t"}])
    assert r["displays"] == [None, None] and r["warnings"] == []


def test_renderer_compare_warns_when_the_displays_differ(tmp_runtime, monkeypatch):
    sb = session.new_session(kind="game", binary="/bin/true", fs2path="/tmp", mods=[],
                             mission=None, renderer="vulkan", width=1, height=1, switches={},
                             allow_eval=False, extra_args=[])
    runs = [{**_run("sa000000", t=_state()), "display_server": "xvfb", "warnings": ["w"]},
            {**_run(sb.id, t=_state()), "display_server": "weston", "warnings": ["no seed"]}]
    calls = []
    monkeypatch.setattr(compare, "_run_once", lambda *a: calls.append(a) or runs.pop(0))
    monkeypatch.setattr(compare.programs, "find", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(compare, "diff_images", lambda a, b, out: {"mean_abs_diff": 0.0,
                                                                   "diff_image": out})
    steps = [{"snapshot": "t"}]
    r = compare.renderer_compare("/a", {"mods": "M"}, steps)
    assert r["warnings"] == ["the runs used different displays (opengl: xvfb, vulkan: weston); "
                             "give both the same --display", "opengl: w", "vulkan: no seed"]
    # Both runs share one seed (compare.shared_seed), so the seed is not the difference.
    seed = calls[0][1]["seed"]
    assert calls == [("/a", {"mods": "M", "seed": seed}, steps, "opengl"),
                     ("/a", {"mods": "M", "seed": seed}, steps, "vulkan")]
    assert (r["opengl"], r["vulkan"], r["renderers"]) == ("sa000000", sb.id, ["opengl", "opengl"])
    assert r["displays"] == ["xvfb", "weston"] and set(r["snapshots"]) == {"t"}


def test_compare_gives_both_builds_one_seed_and_reports_the_trace(fake_runs, monkeypatch):
    # QA TA-9: dropping shared_seed from compare() passed the unit tier
    traced = []
    monkeypatch.setattr(compare.observe, "trace_diff_or_error",
                        lambda a, b: traced.append((a, b)) or {"diverged": False})
    fake_runs({"t": _state()}, {"t": _state()})
    r = _compare()
    a, b = fake_runs.launches
    assert isinstance(a.get("seed"), int) and a["seed"] >= 1 and a["seed"] == b["seed"]
    assert r["trace"] == {"diverged": False} and traced == [("sa000000", traced[0][1])]
    assert traced[0][1] not in (None, "sa000000")             # the second run's id, not dropped


def test_compare_passes_on_what_each_launch_warned_about(fake_runs, monkeypatch):
    # issue #31: a seed that one build did not take showed only as repeatability "unseeded".
    fake_runs({"t": _state()}, {"t": _state()})
    assert _compare()["warnings"] == []
    once, told = compare._run_once, iter((["seed 7 was not passed", "two"], ["three"]))
    monkeypatch.setattr(compare, "_run_once", lambda *a: {**once(*a), "warnings": next(told)})
    fake_runs({"t": _state()}, {"t": _state()})
    assert _compare()["warnings"] == ["a: seed 7 was not passed", "a: two", "b: three"]


def test_compare_reports_both_runs_repeatability_and_warns_when_they_differ(fake_runs):
    # QA FR8-2: an unscanned AppImage beside an unpacked build repeats differently
    fake_runs({"t": _state()}, {"t": _state()})
    r = _compare()
    assert set(r["repeatability"]) == {"a", "b"} and "repeatability_warning" not in r
    assert compare._repeat_pair({"repeatability": {"level": "seeded", "notes": []}},
                                {"repeatability": {"level": "unseeded", "notes": []}}
                                )["repeatability_warning"].startswith("the runs repeat differently")
    # same level, one build unscanned (hooks off): the case FR8-2 named (FR9-1)
    # built by features.repeatability, so a change of its wording breaks this test (FR10-7)
    feats = {"flags": dict.fromkeys(features.FLAGS, True), "hooks": [], "scanned": True}
    seeded = features.repeatability(7, [], feats)
    packed = features.repeatability(7, [], {**feats, "scanned": False})
    assert seeded["level"] == packed["level"]
    assert "could not be scanned" in compare._repeat_pair(
        {"repeatability": seeded}, {"repeatability": packed})["repeatability_warning"]
    # notes that differ in a flag neither launch used are not a warning (FR9-5)
    no_headless = {**feats["flags"], "-headless": False}
    other = features.repeatability(7, [], {**feats, "flags": no_headless})
    assert "repeatability_warning" not in compare._repeat_pair({"repeatability": seeded},
                                                               {"repeatability": other})
    # the same level, but one run was handed a hook the other was not (a scan's miss in one,
    # the build's reference in the other): their event records differ in kind whatever the
    # builds do, and that is said
    with_ref = {**seeded, "hooks_off": []}
    by_scan = {**seeded, "hooks_off": ["On Message Received", "On Ship Damage"]}
    warned = compare._repeat_pair({"repeatability": with_ref}, {"repeatability": by_scan})
    assert warned["repeatability_warning"] == (
        "the runs were not handed the same engine hooks (On Message Received, On Ship Damage "
        "in one run only), so their event records differ in kind: a build that lacks the hook, "
        "or only a scan that missed it in one run (each run's hooks_off, and its launch "
        "warnings, say which)")
    for same in (by_scan, with_ref):
        assert "repeatability_warning" not in compare._repeat_pair(
            {"repeatability": same}, {"repeatability": dict(same)})
    # a record from before the list was kept has nothing to compare
    assert "repeatability_warning" not in compare._repeat_pair({"repeatability": seeded},
                                                               {"repeatability": by_scan})


def test_an_unread_part_is_named_as_not_compared_not_as_a_difference():
    # issue #84 review F84-4: two runs of one build on a mission with "Wave" and "wave" are not
    # identical, but "1 state difference(s)" read as if the builds differed
    a = {**_run("sa000000", t=_state()), "display_server": "xvfb"}
    b = {**_run("sb000000", t=_state()), "display_server": "xvfb"}
    snap = {"state_diffs": [{"kind": "event_name_shared", "name": "Wave",
                             "count": {"a": 2, "b": 2}}],
            "ships_truncated": False, "goals_truncated": False, "events_truncated": False,
            "image": {"mean_abs_diff": 0.0}}
    r = compare._verdict(a, b, {"t": snap}, compare._DEFAULT_TOL)
    assert r["identical_within_tolerance"] is False and r["states_identical"] is False
    assert r["not_identical_because"] == [
        "t: not compared, Wave: the later events of a shared name (the engine reads the first "
        "one's status only), or a value neither run could read"]
    # a status_unknown entry is "not compared" too (G84-11 a), and names are listed once each
    # and capped (G84-10 b, G84-11 c)
    snap["state_diffs"] = [{"kind": "status_unknown", "of": "event", "name": f"E{n:02} (x)"}
                           for n in range(12)] * 2
    why = compare._verdict(a, b, {"t": snap}, compare._DEFAULT_TOL)["not_identical_because"]
    snap10 = {**snap, "state_diffs": snap["state_diffs"][:10]}       # exactly at the cap (W84-4)
    why10 = compare._verdict(a, b, {"t": snap10}, compare._DEFAULT_TOL)["not_identical_because"]
    assert "more" not in why10[0] and "E09 (x)" in why10[0]
    assert why == ["t: not compared, " + ", ".join(f"E{n:02} (x)" for n in range(10)) +
                   " and 2 more: the later events of a shared name (the engine reads the first "
                   "one's status only), or a value neither run could read"]
    snap["state_diffs"].append({"kind": "event", "name": "E", "a": "pending", "b": "true"})
    r = compare._verdict(a, b, {"t": snap}, compare._DEFAULT_TOL)
    assert r["not_identical_because"][0] == "t: 1 state difference(s)"


def test_compare_require_seed_refuses_before_any_launch(monkeypatch):
    # issue #88: a build without -seed runs unseeded whatever compare asks
    checked = []
    monkeypatch.setattr(compare.launcher, "check_takes_seed", checked.append)
    compare.require_seed({}, ["/a", "/b"])
    assert checked == ["/a", "/b"]
    with pytest.raises(HarnessError) as e:
        compare.require_seed({"seed": 0}, ["/a"])
    assert "seed" in e.value.message
    order = []
    monkeypatch.setattr(compare, "require_seed", lambda launch, bins: order.append(bins))
    monkeypatch.setattr(compare, "compare", lambda *a: order.append("ran") or {})
    monkeypatch.setattr(compare, "_load_steps", lambda path: [{"snapshot": "t"}])
    args = type("A", (), {"a": "/a", "b": "/b", "launch": "{}", "steps": "s.json",
                          "pos_tol": 1.0, "hull_tol": 1.0, "image_tol": 0.01,
                          "require_seed": True, "checks": None})()
    compare._cli_compare(args)
    assert order == [["/a", "/b"], "ran"]
    args.require_seed = False                     # C88-6: not checked unless asked
    order.clear()
    compare._cli_compare(args)
    assert order == ["ran"]


def _compare_args(**kw):
    return argparse.Namespace(**{"a": "/a", "b": "/b", "launch": "{}", "steps": "s.json",
                                 "pos_tol": 1.0, "hull_tol": 1.0, "image_tol": 0.01,
                                 "require_seed": False, "checks": None, **kw})


def test_compare_checks_gives_a_verdict_on_each_run(monkeypatch, tmp_path):
    # issue #93; the file is read once, before the launches: a run can take an hour
    path = tmp_path / "c.json"
    path.write_text('[{"name": "n", "forbid": {"kind": "death"}}]', encoding="utf-8")
    monkeypatch.setattr(compare, "_load_steps", lambda _path: [{"snapshot": "t"}])

    def ran(*a):
        path.unlink()
        return {"a": "s1", "b": "s2", "identical_within_tolerance": True}
    monkeypatch.setattr(compare, "compare", ran)
    asked = []

    def judge(sid, wanted):
        asked.append((sid, wanted))
        if sid == "s2":
            raise HarnessError(EXIT_REFUSED, "no log", "launch again")
        return {"id": sid, "verdict": "failed"}
    monkeypatch.setattr(compare.checks, "judge", judge)
    out = compare._cli_compare(_compare_args(checks=str(path)))
    assert out == {"a": "s1", "b": "s2", "identical_within_tolerance": True,
                   "checks": {"a": {"id": "s1", "verdict": "failed"},
                              "b": {"id": "s2", "error": "no log", "hint": "launch again",
                                    "code": EXIT_REFUSED, "details": {}}}}
    assert asked == [(s, [{"name": "n", "forbid": {"kind": "death"}}]) for s in ("s1", "s2")]


def test_a_failed_comparison_names_the_runs_that_were_through(monkeypatch):
    # issue #93: with them the caller can still run `checks` on a run that finished
    def once(binary, launch, steps, renderer):
        if binary == "/b":
            raise HarnessError(EXIT_ENGINE, "engine gone", "", {"id": "s2"})
        return {"id": "s1", "snapshots": {}}
    monkeypatch.setattr(compare, "_run_once", once)
    with pytest.raises(HarnessError) as e:
        compare._run_both({"a": ("/a", "opengl"), "b": ("/b", "opengl")}, {}, [], {})
    assert e.value.details["finished"] == {"a": "s1"}
    assert (e.value.details["id"], e.value.details["run"]) == ("s2", "b")
    with pytest.raises(HarnessError) as e:
        compare._run_both({"a": ("/b", "opengl"), "b": ("/a", "opengl")}, {}, [], {})
    assert "finished" not in e.value.details


def test_a_tool_that_fails_in_a_run_keeps_the_ids_of_both(monkeypatch):
    # issue #93: systemctl timing out in run b left an error with no id, run or finished
    ids, stopped = iter(("s1", "s2", "s3")), []
    monkeypatch.setattr(compare.launcher, "launch", lambda req: {
        "id": next(ids), "renderer": "opengl", "warnings": ["w"]})
    monkeypatch.setattr(compare.launcher, "stop", stopped.append)

    def scenario_run(sid, steps):
        if sid == "s1":
            return {}
        raise subprocess.TimeoutExpired("systemctl", 10)
    monkeypatch.setattr(compare.scenario, "run", scenario_run)
    runs = {"a": ("/a", "opengl"), "b": ("/b", "opengl")}
    with pytest.raises(HarnessError, match="TimeoutExpired") as e:
        compare._run_both(runs, {}, [], {})
    assert e.value.code == EXIT_ENGINE and stopped == ["s1", "s2"]
    assert e.value.details == {"id": "s2", "run": "b", "finished": {"a": "s1"},
                               "launch_warnings": ["a: w", "b: w"]}
    # the launch itself: no id to give for b, and still a's

    def once(binary, *a):
        if binary == "/b":
            raise OSError("gone")
        return {"id": "s1", "snapshots": {}}
    monkeypatch.setattr(compare, "_run_once", once)
    with pytest.raises(HarnessError, match="OSError: gone") as e:
        compare._run_both(runs, {}, [], {})
    assert e.value.details == {"run": "b", "finished": {"a": "s1"}}


def test_compare_checks_reads_each_runs_own_log(tmp_runtime, monkeypatch, tmp_path):
    # issue #93: the option joined to the real judge, over two stopped sessions' logs on disk
    path = tmp_path / "c.json"
    path.write_text('[{"name": "in", "expect": {"kind": "arrive", "ship": "Beta 1"}}]',
                    encoding="utf-8")
    ids = []
    for ship in ("Beta 1", "Beta 2"):
        s = session.new_session(kind="game", binary="/bin/true", fs2path="/tmp", mods=[],
                                mission=None, renderer="opengl", width=1, height=1,
                                switches={"observe": True}, allow_eval=False, extra_args=[])
        s.status, s.ended_by, s.exit_info = "stopped", "stop", {"returncode": 0}
        session.save(s)
        log = session.prefs_dir(s) / paths.CHANNEL_REL / "events-0000.txt"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("".join(json.dumps({"t": n, **r}) + "\n" for n, r in enumerate((
            {"i": 1, "k": "mission", "name": "m", "mp": "SINGLEPLAYER",
             "hooks": {"On Ship Arrive": "installed", "On Mission About To End": "installed"}},
            {"i": 2, "k": "arrive", "ship": ship},
            {"i": 3, "k": "mission_end"}))), encoding="utf-8")
        ids.append(s.id)
    monkeypatch.setattr(compare.launcher, "alive", lambda sess: False)
    monkeypatch.setattr(compare, "_load_steps", lambda _path: [{"snapshot": "t"}])
    monkeypatch.setattr(compare, "compare", lambda *a: {"a": ids[0], "b": ids[1]})
    out = compare._cli_compare(_compare_args(checks=str(path)))["checks"]
    assert (out["a"]["id"], out["a"]["verdict"]) == (ids[0], "passed")
    assert out["b"]["id"] == ids[1] and out["b"]["verdict"] == "failed"
    assert out["a"]["final"] is True and out["b"]["final"] is True


def test_compare_refuses_a_bad_check_file_before_any_launch(monkeypatch, tmp_path):
    monkeypatch.setattr(compare, "_load_steps", lambda path: [{"snapshot": "t"}])
    monkeypatch.setattr(compare, "compare", lambda *a: pytest.fail("launched"))
    path = tmp_path / "c.json"
    path.write_text('[{"name": "n", "forbid": {"kind": "deaht"}}]', encoding="utf-8")
    with pytest.raises(HarnessError) as e:
        compare._cli_compare(_compare_args(checks=str(path)))
    assert "deaht" in e.value.message


def test_compare_without_a_check_file_says_nothing_of_checks(monkeypatch):
    monkeypatch.setattr(compare, "_load_steps", lambda path: [{"snapshot": "t"}])
    monkeypatch.setattr(compare, "compare", lambda *a: {"a": "s1", "b": "s2"})
    assert compare._cli_compare(_compare_args()) == {"a": "s1", "b": "s2"}


def test_compare_require_seed_refuses_launches_that_take_no_seed():
    for launch in ({"kind": "qtfred"}, {"role": "host"}):
        with pytest.raises(HarnessError) as e:
            compare.require_seed(launch, [])
        assert "takes no seed" in e.value.message


def test_the_renderer_compare_verb_checks_the_seed_only_when_asked(monkeypatch):
    calls = []
    monkeypatch.setattr(compare, "require_seed", lambda launch, bins: calls.append(bins))
    monkeypatch.setattr(compare, "renderer_compare", lambda *a: calls.append("ran") or {})
    monkeypatch.setattr(compare, "_load_steps", lambda path: [{"snapshot": "t"}])
    args = type("A", (), {"binary": "/x", "launch": "{}", "steps": "s.json",
                          "require_seed": True})()
    compare._cli_rc(args)
    args.require_seed = False
    compare._cli_rc(args)
    assert calls == [["/x"], "ran", "ran"]


def test_a_launch_that_is_not_an_object_is_a_usage_error():
    # W88-10: a JSON list gave a traceback
    with pytest.raises(HarnessError) as e:
        compare._launch_object("[]")
    assert e.value.code == compare.EXIT_USAGE
    assert compare._launch_object('{"mission": "x"}') == {"mission": "x"}


def test_a_step_that_ends_otherwise_is_a_finding_of_its_run_not_a_failure(monkeypatch):
    # issue #85 review C85-1: a pilot step that collides in one run is what compare is for;
    # the run keeps its snapshots so far, is stopped, and the other run still goes ahead
    stopped = []
    monkeypatch.setattr(compare.launcher, "launch",
                        lambda req: {"id": "s1", "renderer": "opengl", "warnings": []})
    monkeypatch.setattr(compare.launcher, "stop", stopped.append)
    reply = {"stopped_because": "collision"}

    def run(sid, steps):
        raise HarnessError(9, "scenario step 2 (pilot) stopped "
                           "because 'collision', not 'time': the steps after it did not run",
                           details={"step": 2, "reply": reply, "outcome": True,
                                    "snapshots": {"t0": "snap"}})
    monkeypatch.setattr(compare.scenario, "run", run)
    r = compare._run_once("/a", {}, [], "opengl")
    assert r["snapshots"] == {"t0": "snap"} and stopped == ["s1"]
    assert r["step_outcome"] == {"step": 2, "reply": reply, "message": "scenario step 2 (pilot) "
                                 "stopped because 'collision', not 'time': the steps after it "
                                 "did not run"}
    v = compare._verdict({**r, "display_server": "x"}, {**_run("b", t0=_state()),
                         "display_server": "x"}, {}, compare._DEFAULT_TOL)
    assert v["identical_within_tolerance"] is False
    assert v["not_identical_because"][0].startswith("run a: scenario step 2 (pilot) stopped")


def test_any_other_step_error_still_ends_the_comparison(monkeypatch):
    monkeypatch.setattr(compare.launcher, "launch",
                        lambda req: {"id": "s1", "renderer": "opengl", "warnings": []})
    monkeypatch.setattr(compare.launcher, "stop", lambda sid: None)

    def run(sid, steps):
        raise HarnessError(7, "advance pauses the game", details={"step": 0, "snapshots": {}})
    monkeypatch.setattr(compare.scenario, "run", run)
    with pytest.raises(HarnessError) as e:
        compare._run_once("/a", {}, [], "opengl")
    assert e.value.code == 7 and e.value.details["step"] == 0


def _outcome(step, why="collision"):
    return {"step": step, "message": f"scenario step {step} (pilot) stopped because {why!r}, "
            "not 'time': the steps after it did not run", "reply": {"stopped_because": why}}


def test_compare_reports_both_runs_step_outcomes(fake_runs, monkeypatch):
    # G85-10 a/b: the reply carries both runs' outcomes and the verdict names run b's
    once = compare._run_once
    monkeypatch.setattr(compare, "_run_once",
                        lambda *a: {**once(*a), "step_outcome": _outcome(1) if a[0] == "/b"
                                    else None})
    fake_runs({"t": _state()}, {"t": _state()})
    r = _compare()
    assert r["step_outcomes"] == {"a": None, "b": _outcome(1)}
    assert r["not_identical_because"] == [f"run b: {_outcome(1)['message']} (step_outcomes)"]


def test_the_same_ending_in_both_runs_is_one_line_and_no_snapshot_is_explained():
    # G85-6
    a = {**_run("sa000000"), "display_server": "x", "step_outcome": _outcome(2)}
    b = {**_run("sb000000"), "display_server": "x", "step_outcome": _outcome(2)}
    why = compare._verdict(a, b, {}, compare._DEFAULT_TOL)["not_identical_because"]
    assert why == [f"both runs: {_outcome(2)['message']} (step_outcomes)",
                   "no snapshot was taken by both runs; a step ended the run before its "
                   "snapshots (step_outcomes)"]
    b["step_outcome"] = _outcome(2, "player_dead")
    why = compare._verdict(a, b, {}, compare._DEFAULT_TOL)["not_identical_because"]
    assert why[:2] == [f"run a: {_outcome(2)['message']} (step_outcomes)",
                       f"run b: {_outcome(2, 'player_dead')['message']} (step_outcomes)"]


def test_renderer_compare_warns_of_a_step_outcome(tmp_runtime, monkeypatch):
    sb = session.new_session(kind="game", binary="/bin/true", fs2path="/tmp", mods=[],
                             mission=None, renderer="vulkan", width=1, height=1, switches={},
                             allow_eval=False, extra_args=[])
    runs = [{**_run("sa000000", t=_state()), "display_server": "x", "warnings": []},
            {**_run(sb.id, t=_state()), "display_server": "x", "warnings": [],
             "step_outcome": _outcome(0)}]
    monkeypatch.setattr(compare, "_run_once", lambda *a: runs.pop(0))
    monkeypatch.setattr(compare.programs, "find", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(compare, "diff_images", lambda a, b, out: {"mean_abs_diff": 0.0,
                                                                   "diff_image": out})
    r = compare.renderer_compare("/a", {}, [{"snapshot": "t"}])
    assert r["step_outcomes"] == {"opengl": None, "vulkan": _outcome(0)}
    assert r["warnings"] == [f"vulkan: {_outcome(0)['message']}"]


def test_a_finished_runs_outcome_survives_the_other_runs_error(monkeypatch):
    # G85-7
    runs = iter([{**_run("sa000000"), "warnings": [], "step_outcome": _outcome(1)}])

    def run_once(binary, launch, steps, renderer):
        r = next(runs, None)
        if r is None:
            raise HarnessError(EXIT_ENGINE, "engine gone")
        return r
    monkeypatch.setattr(compare, "_run_once", run_once)
    with pytest.raises(HarnessError) as e:
        compare._run_both({"a": ("/a", "opengl"), "b": ("/b", "opengl")}, {}, [],
                          compare._DEFAULT_TOL)
    assert e.value.details["run"] == "b" and e.value.details["step_outcomes"] == {"a": _outcome(1)}


def test_a_step_outcome_survives_a_stop_that_fails(monkeypatch):
    # W85-4: the run ended with a step outcome, then launcher.stop raised
    monkeypatch.setattr(compare.launcher, "launch",
                        lambda req: {"id": "s1", "renderer": "opengl", "warnings": []})

    def stop(sid):
        raise HarnessError(EXIT_ENGINE, "stop failed")
    monkeypatch.setattr(compare.launcher, "stop", stop)

    def run(sid, steps):
        raise HarnessError(9, _outcome(3)["message"],
                           details={"step": 3, "reply": {"stopped_because": "collision"},
                                    "outcome": True, "snapshots": {}})
    monkeypatch.setattr(compare.scenario, "run", run)
    with pytest.raises(HarnessError) as e:
        compare._run_both({"a": ("/a", "opengl"), "b": ("/b", "opengl")}, {}, [],
                          compare._DEFAULT_TOL)
    assert e.value.message == "stop failed" and e.value.details["run"] == "a"
    assert e.value.details["step_outcomes"]["a"]["step"] == 3
