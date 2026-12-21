"""Engine tier: the observation features on a real build (QA TA-1, PR #1).

Every unit test of these runs against Lua stubs, and the stubs once hid that no hook installed on a
real engine (the `engine` library is userdata). These cells run the real thing:
    bounded-run pytest -m engine -p no:xdist tests/test_observe_engine.py
with FSO_BIN (a build that has On Ship Damage, 2026-11-07 or later) and FS2PATH set.
"""
import time

import pytest

from fsoctl import checks, docs, features, game, launcher, observe, session
from tests.engine_helpers import launch_in_mission

pytestmark = pytest.mark.engine


def test_every_scanned_hook_installs_and_the_observation_verbs_answer(engine_env, tmp_runtime):
    _, fso = engine_env
    scanned = [h for h in features.of(str(fso))["hooks"] if h in features.hooks_for(None)]
    sid = launch_in_mission(fso, seed=4242)
    try:
        status = launcher.bridge_info(sid)["hooks"]
        # every hook the scan found is live: a stub/engine mismatch (the userdata bug) shows here
        assert scanned and all(status.get(h) == "installed" for h in scanned), status
        r = observe.advance(sid, observe.Advance(seconds=3))
        assert r["stopped_because"] == "time" and r["paused"] is True, r
        kinds = {e["k"] for e in observe.events(sid, 0, 500)["events"]}
        assert {"mission", "state"} <= kinds, kinds
        st = game.call(sid, "trace_status", {}, timeout=10)
        assert st["checkpoints"] > 0 and st["on_disk"] == st["checkpoints"], st   # issue #14
        logged = observe.summary(sid)["events_logged"]
    finally:
        launcher.stop(sid)
    after = observe.events(sid, 0, 500)
    assert after["from_files"] is True
    assert after["dropped"] is False        # a real copy starts at record 1: nothing lost
    # everything logged up to the pause reached the disk copy (it flushes at each state change)
    assert len(after["events"]) >= logged, (len(after["events"]), logged)
    # and the trace's checkpoints, read from the files after the stop (issue #14 QA TA14-8)
    assert len(observe.read_trace(sid)) >= st["checkpoints"], st


def test_two_seeded_runs_without_a_fixed_step_are_not_called_comparable(engine_env, tmp_runtime):
    # QA #2: the per-second samples fall at different moments in each run
    _, fso = engine_env
    ids = []
    try:
        for _ in range(2):
            sid = launch_in_mission(fso, seed=4242)
            ids.append(sid)
            observe.advance(sid, observe.Advance(seconds=4))
        r = observe.diverge(*ids)
    finally:
        for sid in ids:
            launcher.stop(sid)
    level = launcher._repeatability(session.load(ids[0]))["level"]
    assert r["comparable"] is (level == "fixed_step"), (r, level)
    # each run left its trace on disk (issue #14 QA TA14-8): 4 s advanced, then paused
    assert min(r["checkpoints"].values()) >= 4, r
    if r.get("first"):
        assert isinstance(r["first"].get("sample_skew_sec"), float)


def test_a_stop_from_unpaused_compressed_play_keeps_every_checkpoint(engine_env, tmp_runtime):
    # issue #14 QA WP14-3: writes are paced by the real clock, so at 64x up to 64 checkpoints
    # wait in memory; a stop from unpaused gameplay (compare's path) must still write them all.
    # summary reads the count without writing anything (trace_status would write). A guard, not
    # proof of the stop-time flushes: a paced write during the stop's round trips also lands
    # them (QA FRWP-1); the Lua tests pin the flushes themselves.
    _, fso = engine_env
    sid = launch_in_mission(fso)
    try:
        game.set_time(sid, compression=6400)
        time.sleep(1.5)
        taken = observe.summary(sid)["trace_checkpoints"]
    finally:
        launcher.stop(sid)
    assert taken > 10, taken
    assert len(observe.read_trace(sid)) >= taken, (len(observe.read_trace(sid)), taken)


def test_the_hook_list_is_the_scans_until_the_build_has_a_reference(engine_env, tmp_runtime,
                                                                    tmp_path, monkeypatch):
    # Both cells on a real engine, with a cache folder of its own (the developer's may or may
    # not hold a reference for this build, and the test above then takes either path). The
    # reference is made with NO mods and used by a launch with the test's mods: hooks are the
    # engine's. On a GCC release build the scan misses On Message Received and the reference
    # adds it; on any build, every name handed over must install (a wrong one ends the session)
    # and every other name is "not in this build" by the engine's own list.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _, fso = engine_env
    scanned = [h for h in features.of(str(fso))["hooks"] if h in features.hooks_for(None)]

    def launched():
        sid = launch_in_mission(fso)
        try:
            return session.load(sid).switches, launcher.bridge_info(sid)["hooks"]
        finally:
            launcher.stop(sid)
    sw, status = launched()
    assert (sw["hooks_from"], sw["hooks"]) == ("scan", scanned)
    for hook in features.hooks_for(None):
        if hook in scanned:
            assert status[hook] == "installed", (hook, status)
        else:
            assert status[hook].startswith("not found in this build's file"), (hook, status)
    docs.api_docs(str(fso), [])
    listed = docs.reference_hooks(features.of(str(fso))["sha12"])
    assert listed and set(scanned) <= listed, (scanned, listed)
    sw, status = launched()
    handed = [h for h in features.hooks_for(None) if h in listed]
    assert (sw["hooks_from"], sw["hooks"], sw["hooks_mismatch"]) == ("reference", handed, [])
    for hook in features.hooks_for(None):
        assert status[hook] == ("installed" if hook in handed else "not in this build"), (
            hook, status)


def test_a_real_run_says_what_it_could_record_and_its_end_leaves_the_last_look(
        engine_env, tmp_runtime, tmp_path):
    # issue #83: the unit tests feed `checks` hand-made records and the bridge's tests read a
    # stubbed engine; this is where the bridge's real "mission" record meets checks' reading
    # of it, and where the final look's own record is seen after a mission that really ended
    _, fso = engine_env
    file = tmp_path / "checks.json"
    file.write_text('[{"name": "nobody dies", "forbid": {"kind": "death", "ship": "Nobody 9"}},'
                    ' {"name": "no such goal", "forbid": {"kind": "goal", "name": "Nobody 9"}}]',
                    encoding="utf-8")
    sid = launch_in_mission(fso)
    try:
        observe.advance(sid, observe.Advance(seconds=2, pause_after=False))
        run = observe.events(sid, 0, 500, ["mission"])["events"][-1]
        hooks = launcher.bridge_info(sid)["hooks"]
        assert run["hooks"] == hooks and run["mp"] == "SINGLEPLAYER", run
        assert run["poll_events"] is True and hooks["On Ship Death Started"] == "installed"
        live = checks.run(sid, str(file))
        assert [c["why"] for c in live["checks"]] == ["not seen yet; the window is still open"] * 2
        game.sexp(sid, "( end-mission )", "run")
        end = time.monotonic() + 60
        kinds: list = []
        while time.monotonic() < end and kinds != ["mission_end", "final_look"]:
            time.sleep(0.5)
            kinds = [e["k"] for e in observe.events(sid, 0, 500, ["mission_end", "final_look"])[
                "events"]]
        assert kinds == ["mission_end", "final_look"], kinds
        done = checks.run(sid, str(file))
        assert [(c["verdict"], c["why"]) for c in done["checks"]] == [("passed", "not seen")] * 2
    finally:
        launcher.stop(sid)


def test_checks_decide_a_goal_after_an_ordinary_stop_from_gameplay(engine_env, tmp_runtime,
                                                                  tmp_path):
    # issue #83, the cell an agent meets most: play, stop, then ask. A stop from unpaused
    # gameplay leaves the last look to the engine's own end of the mission (the bridge's
    # closing look steps aside), so the stopped session's log must hold mission_end AND the
    # final_look record, or every goal and event check on a stopped session would be
    # inconclusive ("no record of the bridge's last look").
    _, fso = engine_env
    file = tmp_path / "checks.json"
    file.write_text('[{"name": "no goal failed", "forbid": {"kind": "goal", "status": "failed"}},'
                    ' {"name": "nobody dies", "forbid": {"kind": "death", "ship": "Nobody 9"}}]',
                    encoding="utf-8")
    sid = launch_in_mission(fso)
    try:
        observe.advance(sid, observe.Advance(seconds=2, pause_after=False))
    finally:
        stopped = launcher.stop(sid)
    kinds = [e["k"] for e in observe.events(sid, 0, 500, ["mission_end", "final_look",
                                                          "closing_look"])["events"]]
    assert kinds == ["mission_end", "final_look"], (kinds, stopped)
    done = checks.run(sid, str(file))
    assert [(c["verdict"], c["why"]) for c in done["checks"]] == [("passed", "not seen")] * 2, done
    assert done["final"] is True, done
