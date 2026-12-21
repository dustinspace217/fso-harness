"""Engine tier: the observation features on a real build (QA TA-1, PR #1).

Every unit test of these runs against Lua stubs, and the stubs once hid that no hook installed on a
real engine (the `engine` library is userdata). These cells run the real thing:
    bounded-run pytest -m engine -p no:xdist tests/test_observe_engine.py
with FSO_BIN (a build that has On Ship Damage, 2026-11-07 or later) and FS2PATH set.
"""
import time

import pytest

from fsoctl import docs, features, game, launcher, observe, session
from tests.engine_helpers import launch_in_mission

pytestmark = pytest.mark.engine


def test_every_scanned_hook_installs_and_the_observation_verbs_answer(engine_env, tmp_runtime):
    _, fso = engine_env
    scanned = features.of(str(fso))["hooks"]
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
    scanned = features.of(str(fso))["hooks"]

    def launched():
        sid = launch_in_mission(fso)
        try:
            return session.load(sid).switches, launcher.bridge_info(sid)["hooks"]
        finally:
            launcher.stop(sid)
    sw, status = launched()
    assert (sw["hooks_from"], sw["hooks"]) == ("scan", scanned)
    for hook in features.HOOKS:
        if hook in scanned:
            assert status[hook] == "installed", (hook, status)
        else:
            assert status[hook].startswith("not found in this build's file"), (hook, status)
    docs.api_docs(str(fso), [])
    listed = docs.reference_hooks(features.of(str(fso))["sha12"])
    assert listed and set(scanned) <= listed, (scanned, listed)
    sw, status = launched()
    handed = [h for h in features.HOOKS if h in listed]
    assert (sw["hooks_from"], sw["hooks"], sw["hooks_mismatch"]) == ("reference", handed, [])
    for hook in features.HOOKS:
        assert status[hook] == ("installed" if hook in handed else "not in this build"), (
            hook, status)
