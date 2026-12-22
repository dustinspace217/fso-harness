"""Replay skips actions that did not run and never leaks the session it launched (QA SL-11, SL-9,
TA-8). launcher.launch / launcher.stop are stubbed: these are unit tests of replay's own logic."""
import argparse
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from fsoctl import channel, checks, launcher, paths, record, session
from fsoctl.errors import EXIT_ENGINE, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from tests.fake_bridge import FakeBridge


def _s():
    return session.new_session(kind="game", binary="/bin/true", fs2path="/tmp", mods=[],
                               mission=None, renderer="opengl", width=1, height=1, switches={},
                               allow_eval=False, extra_args=[])


@pytest.fixture
def src(tmp_runtime, monkeypatch):
    """A source session with a journal, a stubbed launcher, and a log of what replay issued."""
    s = _s()
    rows = [("sexp", {"expr": "( a )"}, "ok"), ("sexp", {"expr": "( b )"}, "refused"),
            ("pilot", {"seconds": 1}, "timeout"), ("time", {"pause": True}, "ok")]
    for kind, args, outcome in rows:
        record.write(s, {**record.entry(s, kind, args), "state": None}, outcome)
    # A journal line from before outcomes existed: it was written before sending, so whether it
    # ran is unknown; replay keeps the old behaviour and re-issues it.
    record.write(s, {**record.entry(s, "keys", {"keys": ["a"]}), "state": None}, "ok")
    path = session.run_dir(s) / record.JOURNAL
    lines = path.read_text().splitlines()
    lines[-1] = lines[-1].replace(', "outcome": "ok"', "")
    path.write_text("\n".join(lines) + "\n")

    new = _s()
    stopped, issued = [], []
    monkeypatch.setattr(launcher, "launch", lambda req: {"id": new.id, "warnings": ["software"]})
    monkeypatch.setattr(launcher, "stop", lambda sid: stopped.append(sid) or {"id": sid})
    monkeypatch.setattr(record, "_issue", lambda sid, kind, args: issued.append((sid, kind, args)))
    return {"src": s, "new": new, "stopped": stopped, "issued": issued}


def test_replay_skips_actions_that_did_not_run(src):
    r = record.replay(src["src"].id, speed=1000)
    assert [(k, a) for _, k, a in src["issued"]] == [
        ("sexp", {"expr": "( a )"}), ("time", {"pause": True}), ("keys", {"keys": ["a"]})]
    assert r["replayed"] == 3 and r["id"] == src["new"].id
    assert r["skipped"] == [{"index": 1, "kind": "sexp", "outcome": "refused"},
                            {"index": 2, "kind": "pilot", "outcome": "timeout"}]
    assert src["stopped"] == []          # a good replay leaves its session running


def test_replay_error_stops_the_new_session_and_names_it(src, monkeypatch):
    def refuse(sid, kind, args):
        raise HarnessError(EXIT_REFUSED, "no", "hint")
    monkeypatch.setattr(record, "_issue", refuse)
    with pytest.raises(HarnessError) as e:
        record.replay(src["src"].id, speed=1000)
    assert e.value.code == EXIT_REFUSED and e.value.details == {
        "id": src["new"].id, "launch_warnings": ["software"]}       # issue #31
    assert e.value.message and e.value.hint
    assert src["stopped"] == [src["new"].id]


def test_replay_unexpected_error_stops_the_new_session_too(src, monkeypatch):
    def broken(sid, kind, args):
        raise KeyError("code")            # e.g. a hand-edited journal line missing an arg
    monkeypatch.setattr(record, "_issue", broken)
    with pytest.raises(HarnessError) as e:
        record.replay(src["src"].id, speed=1000)
    assert e.value.code == EXIT_USAGE and e.value.details == {
        "id": src["new"].id, "launch_warnings": ["software"]}       # issue #31
    assert "KeyError" in e.value.message and e.value.hint
    assert src["stopped"] == [src["new"].id]


def test_replay_stop_failure_does_not_hide_the_original_error(src, monkeypatch):
    def refuse(sid, kind, args):
        raise HarnessError(EXIT_REFUSED, "no", "hint")

    def stop_fails(sid):
        raise HarnessError(EXIT_ENGINE, "stop failed", "x")
    monkeypatch.setattr(record, "_issue", refuse)
    monkeypatch.setattr(launcher, "stop", stop_fails)
    with pytest.raises(HarnessError) as e:
        record.replay(src["src"].id, speed=1000)
    assert e.value.code == EXIT_REFUSED and e.value.details == {
        "id": src["new"].id, "launch_warnings": ["software"]}       # issue #31
    assert "stop failed" in e.value.hint


def test_replay_state_wait_timeout_quotes_heartbeat_age(tmp_runtime, monkeypatch):
    # QA SL-10: replay's "never reached" message used the last heartbeat as if it were current.
    s = _s()
    ch = channel.Channel(s)
    ch.dir.mkdir(parents=True)
    (ch.dir / "ready.json").write_text('{"state": "GS_STATE_BRIEFING"}')
    then = time.time() - 60
    os.utime(ch.dir / "ready.json", (then, then))
    monkeypatch.setattr(record, "_STATE_WAIT_SEC", 0.3)
    with pytest.raises(HarnessError) as e:
        record._wait_state(s, "GS_STATE_GAME_PLAY")
    assert e.value.code == EXIT_TIMEOUT and "GS_STATE_BRIEFING" in e.value.message
    assert "stale" in e.value.message and e.value.hint


# ---- X-1: a replayed shadow-folder session gets its own fresh shadow folder ------------------

def _shadow_source(tmp_path, cwd_name="abcd1234"):
    """A source session whose cwd is a shadow folder under the runtime root, like frame_stats'."""
    fs2 = tmp_path / "fs2"
    (fs2 / "data").mkdir(parents=True)
    (fs2 / "root.vp").write_bytes(b"VPVP")
    old = paths.runtime_root() / "shadows" / cwd_name
    old.mkdir(parents=True)
    s = session.new_session(kind="game", binary="/bin/true", fs2path=str(fs2), mods=[],
                            mission=None, renderer="opengl", width=1, height=1, switches={},
                            allow_eval=False, extra_args=["-profile_write_file"], cwd=str(old))
    return s, fs2, old


@pytest.mark.symlinks
def test_replay_of_a_shadow_session_gets_a_fresh_shadow(tmp_runtime, tmp_path, monkeypatch):
    # Review finding X-1: the rebuilt request dropped cwd, so -profile_write_file wrote into
    # FS2PATH.
    s, fs2, old = _shadow_source(tmp_path)
    monkeypatch.setenv("FS2PATH", str(fs2))
    req = record.launch_request_for(s)
    new = Path(req.cwd)
    assert new.parent == paths.runtime_root() / "shadows" and new != old
    assert (new / "data").resolve() == (fs2 / "data").resolve()      # a real shadow folder
    assert (new / "root.vp").is_symlink()
    assert req.extra_args == ["-profile_write_file"]


def test_replay_of_a_plain_session_keeps_no_cwd(tmp_runtime):
    req = record.launch_request_for(_s())
    assert req.cwd is None


def test_replay_keeps_the_eval_opt_in(tmp_runtime):
    # QA MU-19: without it every journaled lua or sexp entry would be refused in the replay
    s = _s()
    s.allow_eval = True
    session.save(s)
    assert record.launch_request_for(s).allow_eval is True


@pytest.mark.symlinks
def test_replay_never_reuses_a_missing_shadow(tmp_runtime, tmp_path, monkeypatch):
    # The old folder may have been cleaned up; the replay still gets a working shadow.
    s, fs2, old = _shadow_source(tmp_path)
    monkeypatch.setenv("FS2PATH", str(fs2))
    old.rmdir()
    req = record.launch_request_for(s)
    assert req.cwd and Path(req.cwd).is_dir() and Path(req.cwd) != old


# ---- X-4: replay dispatches on a schedule, not after full recorded gaps -----------------------

@pytest.mark.parametrize(("speed", "want"), [(1.0, [0.0, 2.0, 5.0]), (2.0, [0.0, 2.0, 4.0])])
def test_replay_dispatches_at_scheduled_offsets(tmp_runtime, monkeypatch, speed, want):
    # Review finding X-4: sleeping the whole recorded gap AFTER a synchronous command counted
    # the
    # command's own run time twice. Fake clock: every command takes 2 s; recorded at t=0, 1, 5.
    s = _s()
    for t in (10.0, 11.0, 15.0):                       # offsets count from the first entry
        record.write(s, {"t": t, "kind": "keys", "args": {}, "state": None}, "ok")
    new = _s()
    clock = [100.0]
    sleeps, dispatched = [], []

    def fake_sleep(sec):
        sleeps.append(sec)
        clock[0] += sec

    def issue(sid, kind, args):
        dispatched.append(round(clock[0] - 100.0, 6))
        clock[0] += 2.0
    monkeypatch.setattr(launcher, "launch", lambda req: {"id": new.id})
    monkeypatch.setattr(launcher, "stop", lambda sid: {"id": sid})
    monkeypatch.setattr(record.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(record.time, "sleep", fake_sleep)
    monkeypatch.setattr(record, "_issue", issue)
    record.replay(s.id, speed=speed)
    assert dispatched == want
    assert all(x >= 0 for x in sleeps)                # late entries are not "slept" negatively


# ---- R6 / Y-5: replay order is issue order; uncertain timeouts are replayed and listed -------

def test_journal_keeps_issue_order_when_replies_finish_out_of_order(tmp_runtime, monkeypatch):
    # Y-5: a slow pilot is issued before a fast autopilot but finishes after it, so the journal
    # is appended autopilot-then-pilot. Replay must still issue pilot first.
    s = _s()
    ch = channel.Channel(s)
    with FakeBridge(ch.dir, script={"pilot": 0.6}):
        slow = threading.Thread(target=ch.send, args=("pilot", {"seconds": 1}))
        slow.start()
        time.sleep(0.2)
        ch.send("autopilot", {"on": True})
        slow.join(5)
    assert [e["kind"] for e in record.load(s.id)] == ["autopilot", "pilot"]   # append order
    new, issued = _s(), []
    monkeypatch.setattr(launcher, "launch", lambda req: {"id": new.id})
    monkeypatch.setattr(launcher, "stop", lambda sid: {"id": sid})
    monkeypatch.setattr(record, "_wait_state", lambda sess, want: None)
    monkeypatch.setattr(record, "_issue", lambda sid, kind, args: issued.append(kind))
    record.replay(s.id, speed=1000)
    assert issued == ["pilot", "autopilot"]


def test_replay_reissues_uncertain_timeouts_and_skips_withdrawn(tmp_runtime, monkeypatch):
    s = _s()
    rows = [("sexp", "ok"), ("pilot", "taken_unknown"), ("autopilot", "withdrawn"),
            ("time", "timeout")]                       # "timeout": a fix-wave-1 journal line
    for i, (kind, outcome) in enumerate(rows):
        record.write(s, {"t": float(i), "kind": kind, "args": {}, "state": None}, outcome)
    new, issued = _s(), []
    monkeypatch.setattr(launcher, "launch", lambda req: {"id": new.id})
    monkeypatch.setattr(record, "_issue", lambda sid, kind, args: issued.append(kind))
    monkeypatch.setattr(launcher, "stop", lambda sid: {"id": sid})
    r = record.replay(s.id, speed=1000)
    assert issued == ["sexp", "pilot"]
    assert r["uncertain"] == [{"index": 1, "kind": "pilot"}]
    assert r["skipped"] == [{"index": 2, "kind": "autopilot", "outcome": "withdrawn"},
                            {"index": 3, "kind": "time", "outcome": "timeout"}]


# ---- R3: cancellation (SIGTERM's SystemExit, Ctrl-C) stops the replay's session too ----------

@pytest.mark.parametrize("cancel", [SystemExit(143), KeyboardInterrupt()],
                         ids=["sigterm", "ctrl-c"])
def test_replay_cancelled_in_its_wait_stops_the_new_session(src, monkeypatch, cancel):
    # CR2-1 / SL2-1 / Y-2: `except Exception` let fsoctl's SIGTERM handler's SystemExit(143)
    # through without stopping the engine the replay had launched.
    def interrupted(want_sess, want):
        raise cancel
    monkeypatch.setattr(record, "_wait_state", interrupted)
    with pytest.raises(type(cancel)) as e:
        record.replay(src["src"].id, speed=1000)
    assert e.value is cancel                       # re-raised unchanged, exit code intact
    assert src["stopped"] == [src["new"].id]


# ---- issue #88: a replay is the run it claims to repeat, or says why not ---------------------

@pytest.mark.parametrize("role", launcher.ROLES)
@pytest.mark.parametrize("match", ["m1234567", None])
def test_a_multiplayer_recording_is_refused_not_replayed_as_single_player(tmp_runtime, role,
                                                                          match):
    s = _s()
    s.match, s.role = match, role
    with pytest.raises(HarnessError) as e:
        record.launch_request_for(s)
    assert e.value.code == EXIT_REFUSED and f"multiplayer {role}" in e.value.message


def test_a_sound_recording_replays_with_sound(tmp_runtime):
    s = _s()
    s.sound = True
    assert record.launch_request_for(s).sound is True
    assert record.launch_request_for(_s()).sound is False
    assert record.launch_request_for(s, sound=False).sound is False      # C88-1: --no-sound


def test_the_runtime_and_the_desktop_choice_are_carried(tmp_runtime):
    # C88-7: a long recording replayed under the 1800 s default was ended mid-replay
    s = _s()
    s.runtime_sec, s.visible = 7200, True
    req = record.launch_request_for(s)
    assert (req.runtime_sec, req.visible) == (7200, True)
    old = _s()
    old.runtime_sec = None                                   # an older record has none
    assert record.launch_request_for(old).runtime_sec == 1800
    short = _s()
    short.runtime_sec = 120                                  # G88-1: never below the default
    assert record.launch_request_for(short).runtime_sec == 1800


def _seeded(seed):
    s = _s()
    s.switches["seed"] = seed
    session.save(s)
    return s


def test_require_seed_refuses_an_unseeded_recording_or_a_build_without_seed(tmp_runtime,
                                                                           monkeypatch):
    seen = []
    monkeypatch.setattr(launcher, "check_takes_seed", seen.append)
    with pytest.raises(HarnessError) as e:
        record.require_seed(_seeded(None).id)
    assert e.value.code == EXIT_REFUSED and "ran unseeded" in e.value.message and seen == []
    s = _seeded(1234)
    record.require_seed(s.id)
    record.require_seed(s.id, "/other/build")
    assert seen == ["/bin/true", "/other/build"]
    old = _s()                                       # C88-6: an older record's -seed extra arg
    old.extra_args = ["-seed", "77"]
    session.save(old)
    record.require_seed(old.id)
    assert seen[-1] == "/bin/true"
    assert not list((paths.runtime_root() / "shadows").glob("*"))   # no folder made by asking


def test_the_seed_check_reads_the_build_scan(monkeypatch, tmp_path):
    def scan(flags, scanned=True):
        monkeypatch.setattr(launcher.features, "of",
                            lambda b: {"flags": flags, "hooks": [], "scanned": scanned})
    b = tmp_path / "fs2_open"
    b.write_bytes(b"x")
    b.chmod(0o755)
    scan({"-seed": True})
    launcher.check_takes_seed(str(b))
    scan({})
    with pytest.raises(HarnessError) as e:
        launcher.check_takes_seed(str(b))
    assert e.value.code == EXIT_REFUSED and "no -seed" in e.value.message
    scan({"-seed": True}, scanned=False)
    with pytest.raises(HarnessError) as e:
        launcher.check_takes_seed(str(b))
    assert "could not be scanned" in e.value.message


def test_the_replay_verb_checks_the_seed_before_it_launches(tmp_runtime, monkeypatch):
    order = []
    monkeypatch.setattr(record, "require_seed", lambda sid, b: order.append(("seed", sid, b)))
    monkeypatch.setattr(record, "replay", lambda *a, **k: order.append(("replay", k)) or {})
    args = type("A", (), {"source_id": "s1", "speed": 1.0, "binary": None, "renderer": None,
                          "align": "time", "require_seed": True, "no_sound": False,
                          "checks": None})()
    record._cli_replay(args)
    assert order == [("seed", "s1", None), ("replay", {"sound": None})]    # G88-4


def test_replay_checks_gives_the_new_runs_verdict(tmp_runtime, monkeypatch, tmp_path):
    # issue #93: a bad file is refused before the launch; a good one judges the new session
    args = argparse.Namespace(source_id="s1", speed=1.0, binary=None, renderer=None, align="time",
                              require_seed=False, no_sound=False, checks=str(tmp_path / "c.json"))
    monkeypatch.setattr(record, "replay", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(HarnessError):
        record._cli_replay(args)
    (tmp_path / "c.json").write_text('[{"name": "n", "forbid": {"kind": "death"}}]',
                                     encoding="utf-8")
    monkeypatch.setattr(record, "replay", lambda *a, **k: {"id": "s2", "replayed": 3})
    monkeypatch.setattr(checks, "judge",
                        lambda sid, wanted: {"id": sid, "final": False, "checks": len(wanted)})
    assert record._cli_replay(args) == {"id": "s2", "replayed": 3,
                                        "checks": {"id": "s2", "final": False, "checks": 1}}


@pytest.mark.parametrize("error, said", [
    (HarnessError(EXIT_REFUSED, "no log", "h"), "no log"), (OSError("gone"), "OSError: gone"),
    (subprocess.TimeoutExpired("systemctl", 10), "TimeoutExpired: "),
    (TypeError("unhashable type"), "TypeError: unhashable type")])
def test_a_replay_that_cannot_be_judged_still_says_what_it_did(tmp_runtime, monkeypatch, tmp_path,
                                                               error, said):
    out = _judged(monkeypatch, tmp_path, error)
    assert (out["id"], out["replayed"]) == ("s2", 3)
    assert out["checks"]["id"] == "s2"
    assert out["checks"]["error"].startswith(said)
    assert out["checks"]["hint"]


def test_a_replay_cancelled_while_it_is_judged_stops_its_session(tmp_runtime, monkeypatch,
                                                                 tmp_path):
    # nobody gets the new id then, and the engine would hold a session slot
    stopped = []
    monkeypatch.setattr(launcher, "_stop_on_cancel", stopped.append)
    with pytest.raises(SystemExit):
        _judged(monkeypatch, tmp_path, SystemExit(143))
    assert stopped == ["s2"]


def _judged(monkeypatch, tmp_path, error):
    """Run the replay verb with a check file and a judge that raises `error`."""
    (tmp_path / "c.json").write_text('[{"name": "n", "forbid": {"kind": "death"}}]',
                                     encoding="utf-8")

    def judge(sid, wanted):
        raise error
    monkeypatch.setattr(record, "replay", lambda *a, **k: {"id": "s2", "replayed": 3})
    monkeypatch.setattr(checks, "judge", judge)
    return record._cli_replay(argparse.Namespace(
        source_id="s1", speed=1.0, binary=None, renderer=None, align="time", require_seed=False,
        no_sound=False, checks=str(tmp_path / "c.json")))


def test_require_seed_names_the_real_reason(tmp_runtime, monkeypatch):
    # C88-2: a multiplayer or qtFRED recording is not "unseeded, record again"
    monkeypatch.setattr(launcher, "check_takes_seed", lambda b: None)
    mp = _seeded(None)
    mp.role = "host"
    session.save(mp)
    with pytest.raises(HarnessError) as e:
        record.require_seed(mp.id)
    assert "multiplayer host" in e.value.message
    fred = _seeded(None)
    fred.kind = "qtfred"
    session.save(fred)
    with pytest.raises(HarnessError) as e:
        record.require_seed(fred.id)
    assert "qtfred session" in e.value.message
    # C88-5: a seed asked of a build that could not be scanned
    blind = _seeded(5)
    blind.switches["features"] = {"scanned": False}
    session.save(blind)
    with pytest.raises(HarnessError) as e:
        record.require_seed(blind.id)
    assert "could not be scanned" in e.value.message


def test_the_seed_check_names_a_missing_file(tmp_path):
    with pytest.raises(HarnessError) as e:
        launcher.check_takes_seed(str(tmp_path / "nope"))
    assert e.value.code == EXIT_USAGE and "not an executable file" in e.value.message


def test_the_replay_verb_skips_the_seed_check_unless_asked_and_passes_no_sound(tmp_runtime,
                                                                            monkeypatch):
    # C88-6: an `if True:` mutant of the wrapper would refuse every unscanned build
    calls = []
    monkeypatch.setattr(record, "require_seed", lambda sid, b: calls.append("seed"))
    monkeypatch.setattr(record, "replay", lambda *a, **k: calls.append(("replay", k)) or {})
    args = type("A", (), {"source_id": "s1", "speed": 1.0, "binary": None, "renderer": None,
                          "align": "time", "require_seed": False, "no_sound": True,
                          "checks": None})()
    record._cli_replay(args)
    assert calls == [("replay", {"sound": False})]


def test_replay_launches_with_the_sound_and_runtime_it_was_asked_for(tmp_runtime, monkeypatch):
    # G88-5 and G88-1: what reaches the launch, and G88-2: a sound failure names --no-sound
    s = _s()
    s.sound, s.runtime_sec = True, 120
    session.save(s)
    seen = []

    def launch(req):
        seen.append(req)
        raise HarnessError(EXIT_REFUSED, "no sink", "launch without --sound")
    monkeypatch.setattr(launcher, "launch", launch)
    # a journal whose last entry is 2000 recorded seconds in
    monkeypatch.setattr(record, "_runnable", lambda rows: ([{"t": 0.0}, {"t": 2000.0}], [], []))
    monkeypatch.setattr(record, "load", lambda sid: [])
    with pytest.raises(HarnessError) as e:
        record.replay(s.id, speed=0.7)
    # ceil(2000 / 0.7) + 600 slack; never below the recording's (H88-6: not floor, not 1/speed)
    assert seen[-1].sound is True and seen[-1].runtime_sec == 2858 + 600
    assert "--no-sound" in e.value.hint and "launch without --sound" in e.value.hint
    with pytest.raises(HarnessError) as e:
        record.replay(s.id, speed=2)
    # W88-2: held entries wait for their mission time, so speed 2 does not halve the span
    assert seen[-1].runtime_sec == 2000 + 600
    with pytest.raises(HarnessError) as e:
        record.replay(s.id, speed=2, align="wall")
    assert seen[-1].runtime_sec == 1800                      # wall: 1000 s + slack < floor
    with pytest.raises(HarnessError) as e:
        record.replay(s.id, sound=False)
    assert seen[-1].sound is False and "--no-sound" not in e.value.hint
    quiet = _s()                                             # not a sound recording: no hint
    session.save(quiet)
    with pytest.raises(HarnessError) as e:
        record.replay(quiet.id)
    assert "--no-sound" not in e.value.hint


@pytest.mark.parametrize("speed", [0, -1, float("nan"), float("inf"), 0.001])
def test_a_speed_that_cannot_be_replayed_is_refused(speed):
    with pytest.raises(HarnessError) as e:
        record.offsets([{"t": 0.0}], speed)
    assert e.value.code == EXIT_USAGE
    assert record.offsets([{"t": 0.0}, {"t": 1.0}], 0.01) == [0.0, 100.0]   # W88-7: the edge


def test_the_replay_floor_is_the_launchs_default():
    # H88-4: one number in two places
    assert launcher.LaunchRequest.runtime_sec == record._REPLAY_RUNTIME_MIN


def test_a_silent_replay_of_a_sound_recording_says_so_and_an_empty_journal_launches(
        tmp_runtime, monkeypatch):
    # W88-1: the reply carries the launch's sound and a warning; W88-7: no runnable entries
    s = _s()
    s.sound = True
    session.save(s)
    seen, new = [], _s()
    session.save(new)
    monkeypatch.setattr(launcher, "launch", lambda req: seen.append(req) or
                        {"id": new.id, "warnings": None, "sound": None})
    monkeypatch.setattr(record, "load", lambda sid: [])
    r = record.replay(s.id, sound=False)
    assert r["sound"] is None and seen[-1].runtime_sec == 1800
    assert any("replayed silent" in w for w in r["warnings"])


def test_replay_says_when_it_was_handed_other_hooks_than_the_recording(src):
    # the hook list also depends on whether api_docs has made the build's reference since: a
    # replay can then write kinds of record the recording could not (review of the hook-scan
    # fix)
    def hand(sess, hooks):
        sess.switches["hooks"] = hooks
        session.save(sess)
    hand(src["src"], ["On Ship Arrive"])
    hand(src["new"], ["On Ship Arrive", "On Message Received", "On State End"])
    r = record.replay(src["src"].id, speed=1000)
    assert r["warnings"][-1] == ("the recording and this replay were not handed the same engine "
                                 "hooks (On Message Received, On State End in one only): their "
                                 "event records differ in kind")
    # a recording whose list holds something that is no name (a damaged record) is compared by
    # its names, and the replay still returns (QA HW-8)
    hand(src["src"], ["On Ship Arrive", ["x"], 5])
    assert "On Message Received, On State End" in record.replay(
        src["src"].id, speed=1000)["warnings"][-1]
    hand(src["src"], ["On Ship Arrive"])
    hand(src["new"], ["On Ship Arrive"])
    assert record.replay(src["src"].id, speed=1000)["warnings"] == ["software"]
    # a recording from before the list was kept has nothing to compare
    hand(src["src"], None)
    assert record.replay(src["src"].id, speed=1000)["warnings"] == ["software"]


@pytest.mark.parametrize("silent", [False, True])
def test_replay_does_not_need_the_recording_once_it_has_launched(src, monkeypatch, silent):
    # QA HF-1: a launch cleans up finished sessions older than a day, and the recording can be
    # one of them. Replay read the recording's record again after the run, so a replay that had
    # finished ended in "no session <source>" with its engine left running.
    source, new = src["src"], src["new"]
    source.sound = True
    source.switches["hooks"] = ["On Ship Arrive"]
    session.save(source)
    new.switches["hooks"] = ["On Ship Arrive", "On State End"]
    session.save(new)

    def launch(req):
        shutil.rmtree(session.run_dir(source))           # what the launch's own cleanup does
        return {"id": new.id, "warnings": []}
    monkeypatch.setattr(launcher, "launch", launch)
    r = record.replay(source.id, speed=1000, sound=False if silent else None)
    assert r["id"] == new.id and src["stopped"] == []
    said = " | ".join(r["warnings"])
    assert "On State End in one only" in said                      # still compared
    assert ("recorded with --sound" in said) is silent
