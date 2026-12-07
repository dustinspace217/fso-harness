"""Engine tier: the observation features on a real build (QA TA-1, PR #1).

Every unit test of these runs against Lua stubs, and the stubs once hid that no hook installed on a
real engine (the `engine` library is userdata). These cells run the real thing:
    bounded-run pytest -m engine -p no:xdist tests/test_observe_engine.py
with FSO_BIN (a build that has On Ship Damage, 2026-11-07 or later) and FS2PATH set.
"""
import pytest

from fsoctl import features, game, launcher, observe, session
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
        assert game.call(sid, "trace_status", {}, timeout=10)["checkpoints"] > 0
        logged = observe.summary(sid)["events_logged"]
    finally:
        launcher.stop(sid)
    after = observe.events(sid, 0, 500)
    assert after["from_files"] is True
    assert after["dropped"] is False        # a real copy starts at record 1: nothing lost
    # everything logged up to the pause reached the disk copy (it flushes at each state change)
    assert len(after["events"]) >= logged, (len(after["events"]), logged)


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
    if r.get("first"):
        assert isinstance(r["first"].get("sample_skew_sec"), float)
