"""Launcher lifecycle fixes from QA wave 1 (group B): capacity, cleanup, stop, launch failure paths,
input refusals, status staleness, alive() cost.

Nothing here starts a real scope or engine: scope.* and the bridge channel are stubbed. alive() is
NOT stubbed in the capacity tests (QA TA-2: stubbing it hid starting sessions).
"""
import fcntl
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fsoctl import channel, cli, launcher, paths, runner, scope, session, xinput
from fsoctl.errors import (EXIT_LAUNCH, EXIT_NOT_FOUND, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE,
                           HarnessError)
from fsoctl.launcher import LaunchRequest
from fsoctl.platform import linux_procs


def _mk(**kw):
    base = dict(kind="game", binary="/bin/true", fs2path="/tmp", mods=[], mission=None,
                renderer="opengl", width=1280, height=720, switches={}, allow_eval=False,
                extra_args=[])
    status = kw.pop("status", None)
    base.update(kw)
    s = session.new_session(**base)
    if status:
        s.status = status
        session.save(s)
    return s


def _raises(code, fn, *a, **kw) -> HarnessError:
    """Call fn, assert it raises HarnessError with `code` and a non-empty message and hint."""
    with pytest.raises(HarnessError) as e:
        fn(*a, **kw)
    assert e.value.code == code
    assert e.value.message and e.value.hint
    return e.value


@pytest.fixture
def fs2(tmp_path, monkeypatch):
    """A throwaway FS2PATH (the bridge gets installed into it)."""
    d = tmp_path / "FS2"
    d.mkdir()
    monkeypatch.setenv("FS2PATH", str(d))
    monkeypatch.setattr(scope, "active_units", lambda: [])   # no real harness scopes block it
    return d


@pytest.fixture
def scopes(monkeypatch):
    """Fake systemd: a dict unit -> state word; start() makes a unit active, stop() makes it
    inactive. Records stop() calls in .stopped."""
    class Fake:
        def __init__(self):
            self.states: dict[str, str] = {}
            self.stopped: list[str] = []
    fake = Fake()
    monkeypatch.setattr(scope, "state", lambda unit: fake.states.get(unit, "inactive"))
    monkeypatch.setattr(scope, "is_active", lambda unit: fake.states.get(unit) == "active")

    def stop(unit, timeout=20):
        fake.stopped.append(unit)
        fake.states[unit] = "inactive"
    monkeypatch.setattr(scope, "stop", stop)

    def start(unit, argv, env, log_path, props):
        fake.states[unit] = "active"
        return 4242
    monkeypatch.setattr(scope, "start", start)
    return fake


# ---- capacity (QA SL-1 / CR-6 / TA-1 / SA-7) --------------------------------------------------

def test_capacity_counts_a_starting_session(tmp_runtime, scopes, monkeypatch):
    monkeypatch.setenv("FSO_HARNESS_MAX_SESSIONS", "1")
    s = _mk()                       # status "starting", engine_pid None
    scopes.states[s.scope] = "active"
    e = _raises(EXIT_REFUSED, launcher.check_capacity)
    assert "1 sessions" in e.message


def test_capacity_under_the_cap_does_not_raise(tmp_runtime, scopes, monkeypatch):
    monkeypatch.setenv("FSO_HARNESS_MAX_SESSIONS", "2")
    s = _mk()
    scopes.states[s.scope] = "active"
    _mk(status="running")           # its scope is gone: must not count
    assert [x.id for x in launcher.check_capacity()] == [s.id]


def test_launch_lock_is_held_while_a_session_is_created(tmp_runtime, scopes, fs2, monkeypatch):
    # Another launch holds launch.lock: this one must wait for it (bounded), not race past the
    # capacity check (two parallel launches both passed a cap of 1 before the fix).
    monkeypatch.setattr(launcher, "_LOCK_WAIT", 0.3)
    with open(paths.runtime_root() / "launch.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _raises(EXIT_TIMEOUT, launcher.launch, LaunchRequest(binary="/bin/true"))
    assert session.list_sessions() == []


# ---- cleanup (QA SL-2 / CR-4) -----------------------------------------------------------------

def test_cleanup_keeps_starting_and_still_stopping_sessions(tmp_runtime, scopes):
    starting = _mk()
    scopes.states[starting.scope] = "active"
    stopping = _mk(status="running")
    scopes.states[stopping.scope] = "deactivating"
    done = _mk(status="exited")
    r = launcher.cleanup(0)
    assert r["removed"] == [done.id]
    assert session.run_dir(starting).is_dir() and session.run_dir(stopping).is_dir()


def test_cleanup_keeps_a_starting_record_even_without_a_scope(tmp_runtime, scopes):
    # Between new_session and scope.start a launch's record has no scope yet.
    s = _mk()
    assert launcher.cleanup(0)["removed"] == []
    assert session.run_dir(s).is_dir()


def _old(path: Path, seconds: float = 7200) -> Path:
    """Backdate a folder's mtime (default two hours)."""
    t = time.time() - seconds
    os.utime(path, (t, t))
    return path


def test_cleanup_removes_old_unreferenced_side_folders(tmp_runtime, scopes, tmp_path):
    game = tmp_path / "game" / "data"
    game.mkdir(parents=True)
    (game / "keep.txt").write_text("game data")
    root = paths.runtime_root()
    stale_shadow = root / "shadows" / "aaaaaaaa"
    stale_shadow.mkdir(parents=True)
    (stale_shadow / "data").symlink_to(game)     # shadows link into FS2PATH
    _old(stale_shadow)
    used_shadow = _old(_mkdir(root / "shadows" / "bbbbbbbb"))
    young_shadow = _mkdir(root / "shadows" / "cccccccc")
    foreign = _old(_mkdir(root / "shadows" / "not-ours"))
    stale_fred = root / "fred-missions" / "dddddddd"
    stale_fred.mkdir(parents=True)
    (stale_fred / "m.fs2").write_text("x")
    _old(stale_fred)
    used_fred = root / "fred-missions" / "eeeeeeee"
    used_fred.mkdir(parents=True)
    _old(used_fred)
    live = _mk(status="running", cwd=str(used_shadow), kind="game")
    scopes.states[live.scope] = "active"
    fred = _mk(status="running", kind="qtfred", mission=str(used_fred / "m.fs2"))
    scopes.states[fred.scope] = "active"

    r = launcher.cleanup(600)
    assert sorted(r["removed_folders"]) == sorted([str(stale_shadow), str(stale_fred)])
    assert not stale_shadow.exists() and not stale_fred.exists()
    assert (game / "keep.txt").read_text() == "game data"   # the link was not followed
    for kept in (used_shadow, young_shadow, foreign, used_fred):
        assert kept.is_dir()


def _mkdir(p: Path) -> Path:
    """mkdir -p and return the path."""
    p.mkdir(parents=True)
    return p


# ---- automatic cleanup at launch (2026-11-14: /run/user filled with 929 finished runs) ---------

_DAY = 86400.0


def _aged(days: float, **kw) -> session.Session:
    """A session record created `days` ago, with any record fields given (status, ended_by...)."""
    s = _mk(status=kw.pop("status", None))
    s.created = time.time() - days * _DAY
    for k, v in kw.items():
        setattr(s, k, v)
    session.save(s)
    return s


def _clean_exit(days: float) -> session.Session:
    return _aged(days, status="exited", ended_by="exit", exit_info={"returncode": 0, "at": 1.0})


def _segv(days: float) -> session.Session:
    return _aged(days, status="exited", ended_by="exit",
                 exit_info={"returncode": -11, "signal": "SIGSEGV", "at": 1.0})


def _ready_launch(monkeypatch) -> dict:
    """Launch with the bridge heartbeat and renderer read stubbed; return launch()'s result."""
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries", lambda pid: "")
    return launcher.launch(LaunchRequest(binary="/bin/true"))


def test_launch_deletes_runs_that_ended_cleanly_over_a_day_ago(tmp_runtime, fs2, scopes,
                                                               monkeypatch):
    old_stop, old_exit = _aged(2, status="stopped", ended_by="stop"), _clean_exit(2)
    young = _aged(0.5, status="stopped", ended_by="stop")
    live = _aged(2, status="running")
    scopes.states[live.scope] = "active"
    r = _ready_launch(monkeypatch)
    left = {s.id for s in session.list_sessions()}
    assert old_stop.id not in left and old_exit.id not in left
    assert not session.run_dir(old_stop).exists() and not session.run_dir(old_exit).exists()
    assert {young.id, live.id, r["id"]} <= left
    assert session.run_dir(live).is_dir() and session.run_dir(session.load(r["id"])).is_dir()


@pytest.mark.parametrize("make", [
    _segv,
    lambda d: _aged(d, status="exited", ended_by="runtime_limit"),
    lambda d: _aged(d, status="exited", ended_by="oom"),
    lambda d: _aged(d, status="failed"),
    lambda d: _aged(d, status="running"),      # its scope vanished before the end was written
], ids=["signal", "runtime_limit", "oom", "failed", "vanished"])
def test_launch_keeps_a_crashed_run_for_a_week_then_deletes_it(tmp_runtime, fs2, scopes,
                                                               monkeypatch, make):
    recent, ancient = make(3), make(8)
    _ready_launch(monkeypatch)
    left = {s.id for s in session.list_sessions()}
    assert recent.id in left and session.run_dir(recent).is_dir()
    assert ancient.id not in left


def test_manual_cleanup_keeps_no_crashed_run_longer(tmp_runtime, scopes):
    # The week applies to the automatic run only; `cleanup` keeps its one age for every run.
    crashed = _segv(2)
    assert launcher.cleanup(_DAY)["removed"] == [crashed.id]


def test_automatic_cleanup_failure_never_fails_the_launch(tmp_runtime, fs2, scopes, monkeypatch,
                                                          capsys):
    def broken(*a, **kw):
        raise OSError("disk on fire")
    monkeypatch.setattr(launcher, "_cleanup_locked", broken)
    r = _ready_launch(monkeypatch)
    assert session.load(r["id"]).status == "starting"
    assert "automatic cleanup failed: disk on fire" in capsys.readouterr().err


def test_automatic_cleanup_reports_a_folder_it_could_not_remove(tmp_runtime, fs2, scopes,
                                                                monkeypatch, capsys):
    monkeypatch.setattr(launcher, "_cleanup_locked", lambda *a, **kw: {
        "removed": [], "removed_folders": [], "failed": [{"path": "/x/y", "error": "busy"}]})
    _ready_launch(monkeypatch)
    assert "could not remove /x/y: busy" in capsys.readouterr().err


# ---- stop (QA SL-2 / CR-4, TA-3, SL-7) --------------------------------------------------------

def test_stop_twice_keeps_an_exited_session_and_its_exit_info(tmp_runtime, scopes):
    s = _mk(status="exited")
    info = {"returncode": -11, "signal": "SIGSEGV", "at": 1.0}
    session.update(s.id, lambda x: setattr(x, "exit_info", info))
    for _ in range(2):
        r = launcher.stop(s.id)
        assert r["status"] == "exited" and r["exit_info"] == info
    assert session.load(s.id).status == "exited"


def test_stop_marks_the_stop_for_the_runner(tmp_runtime, scopes):
    s = _mk(status="running")
    scopes.states[s.scope] = "active"
    r = launcher.stop(s.id)
    assert r["status"] == "stopped" and r["runner_first"] == "skipped:no runner recorded"
    assert (session.run_dir(s) / session.STOP_MARKER).exists()
    assert session.load(s.id).ended_by == "stop"
    assert scopes.stopped == [s.scope]


def test_stop_without_a_session_folder_still_stops_its_scope(tmp_runtime, scopes):
    s = _mk(status="running")
    scopes.states[s.scope] = "active"
    shutil.rmtree(session.run_dir(s))       # e.g. a concurrent cleanup removed it
    r = launcher.stop(s.id)
    assert scopes.stopped == [s.scope] and r["id"] == s.id
    _raises(EXIT_NOT_FOUND, launcher.stop, s.id)   # scope gone too: nothing left to stop


# ---- launch failure paths (QA CR-5 / SL-9, TA-4, SF-1, CR-15) ---------------------------------

def test_scope_start_failure_stops_the_session_and_names_it(tmp_runtime, fs2, scopes,
                                                           monkeypatch):
    def boom(*a, **k):
        raise HarnessError(EXIT_LAUNCH, "scope did not become active", "is systemd running?")
    monkeypatch.setattr(scope, "start", boom)
    e = _raises(EXIT_LAUNCH, launcher.launch, LaunchRequest(binary="/bin/true"))
    sid = e.details["id"]
    assert session.load(sid).status == "stopped"


def test_readiness_failure_stops_the_session_and_quotes_bridge_errors(tmp_runtime, fs2, scopes,
                                                                     monkeypatch):
    def no_heartbeat(self, timeout, alive):
        raise HarnessError(EXIT_TIMEOUT, "no bridge heartbeat after 1s", "take a screenshot")
    monkeypatch.setattr(channel.Channel, "wait_ready", no_heartbeat)
    monkeypatch.setattr(channel.Channel, "heartbeat",
                        lambda self: {"state": "GS_STATE_INITIAL_PLAYER_SELECT", "errors": 2,
                                      "last_error": "boom in hook",
                                      "switches": {"skip_briefing": "failed: x"}})
    e = _raises(EXIT_TIMEOUT, launcher.launch, LaunchRequest(binary="/bin/true"))
    assert scopes.stopped == [session.load(e.details["id"]).scope]
    assert "boom in hook" in e.message
    assert e.details["heartbeat"]["switches"] == {"skip_briefing": "failed: x"}


def test_launch_reports_refresh_bridge_errors_and_unknown_renderer(tmp_runtime, fs2, scopes,
                                                                  monkeypatch):
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 1, "last_error": "x",
          "switches": {"skip_movies": "done"}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries", lambda pid: "")
    r = launcher.launch(LaunchRequest(binary="/bin/true"))
    assert r["bridge_refreshed"] is True       # first install into an empty FS2PATH
    assert r["errors"] == 1 and r["last_error"] == "x"
    assert r["switches"] == {"skip_movies": "done"}
    assert r["renderer"] == "unknown"
    assert any(w.startswith("renderer unknown") for w in r["warnings"])
    sess = session.load(r["id"])
    assert sess.runtime_sec == 1800 and sess.memory_max.endswith("K")
    r2 = launcher.launch(LaunchRequest(binary="/bin/true"))
    assert r2["bridge_refreshed"] is False


def test_a_launch_made_for_another_verb_neither_asks_github_nor_uses_up_the_notice(
        tmp_runtime, fs2, scopes, monkeypatch):
    # validate, compare, replay and the rest call launcher.launch for their own purposes: with the
    # check switched ON and a newer release waiting, launch() itself must not ask
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries", lambda pid: "")
    monkeypatch.delenv(launcher.update.OFF_ENV)
    asked = []
    monkeypatch.setattr(launcher.update, "_fetch_latest", lambda: asked.append(1) or "9.0.0")
    r = launcher.launch(LaunchRequest(binary="/bin/true"))
    assert asked == [] and not any("is available" in w for w in r["warnings"])
    # the verb's own check afterwards still finds the notice unused
    assert launcher.update.launch_notice("0.2.0") is not None and asked == [1]


def test_launch_names_a_requested_seed_it_did_not_pass(tmp_runtime, fs2, scopes, monkeypatch):
    # a build whose scan found other names but no -seed flag: the seed is left out (the engine
    # would stop on an unknown flag), and the reply must say so, not only show seed null
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries", lambda pid: "")
    flags = dict.fromkeys(launcher.features.FLAGS, False)
    monkeypatch.setattr(launcher.features, "of", lambda binary: {
        "flags": flags, "hooks": ["On Mission About To End"], "scanned": True})
    r = launcher.launch(LaunchRequest(binary="/bin/true", seed=7))
    assert session.load(r["id"]).switches["seed"] is None
    assert any(w.startswith("seed 7 was not passed") for w in r["warnings"])


@pytest.mark.parametrize("note", ["pointer: test", None])
def test_launch_primes_the_pointer_right_after_ready_and_reports_a_failure(
        tmp_runtime, fs2, scopes, monkeypatch, note):
    # issue #62, QA TA-1/CR-2: called once with the session, after the first heartbeat and
    # before the slower checks (so the move lands before gameplay); its warning is reported
    order = []
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready",
                        lambda self, timeout, alive: order.append("ready") or hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries",
                        lambda pid: order.append("classify") or "")
    monkeypatch.setattr(xinput, "prime_pointer",
                        lambda sess: order.append(("prime", sess.id)) or note)
    r = launcher.launch(LaunchRequest(binary="/bin/true"))
    assert order == ["ready", ("prime", r["id"]), "classify"]
    assert ("pointer: test" in r["warnings"]) is (note is not None)
    assert not [w for w in r["warnings"] if w.startswith("pointer:") and w != note]


def test_qtfred_readiness_timeout_is_a_timeout(tmp_runtime, monkeypatch):
    s = _mk(kind="qtfred")
    monkeypatch.setattr(launcher.xwin, "main_window", lambda *a: None)
    _raises(EXIT_TIMEOUT, launcher._wait_window, s.id, 0.3)


# ---- input refusals (QA CR-14, SA-4 / C9, SA-5 / C10, CR-9) -----------------------------------

def test_existing_pilot_needs_a_source(tmp_runtime, fs2):
    _raises(EXIT_USAGE, launcher.launch,
            LaunchRequest(binary="/bin/true", pilot_mode="existing", pilot_name="Alpha"))
    assert session.list_sessions() == []


def test_copy_pilot_copies_only_that_pilots_files(tmp_runtime, tmp_path):
    src, prefs = tmp_path / "players", tmp_path / "prefs"
    src.mkdir()
    for n in ("Alpha.json", "Alpha.Main.csg", "Alpha.txt", "Beta.json"):
        (src / n).write_text(n)
    launcher._copy_pilot(src, "Alpha", prefs)
    got = sorted(p.name for p in (prefs / "data" / "players").iterdir())
    assert got == ["Alpha.Main.csg", "Alpha.json"]
    e = _raises(EXIT_LAUNCH, launcher._copy_pilot, src, "Gamma", prefs)
    assert "Gamma" in e.message


@pytest.mark.parametrize("mission", ["SM1-01.fs2", "/elsewhere/m.fs2"])
def test_qtfred_refuses_a_mission_that_is_not_a_staged_copy(tmp_runtime, fs2, mission):
    e = _raises(EXIT_REFUSED, launcher.launch,
                LaunchRequest(binary="/bin/true", kind="qtfred", mission=mission))
    assert "fred_open" in e.hint
    assert session.list_sessions() == []


def test_qtfred_accepts_a_staged_copy(tmp_runtime, fs2):
    staged = paths.runtime_root() / "fred-missions" / "abcd1234" / "m.fs2"
    staged.parent.mkdir(parents=True)
    staged.write_text("x")
    launcher._validate(LaunchRequest(binary="/bin/true", kind="qtfred", mission=str(staged)))
    launcher._validate(LaunchRequest(binary="/bin/true", kind="qtfred"))     # untitled


@pytest.mark.parametrize("arg", ["-portable_mode", "-output_sexps", "-output_scripting",
                                 "-profile_write_file", "-mod", "-start_mission", "-pilot"])
def test_extra_args_that_escape_the_session_are_refused(tmp_runtime, fs2, arg):
    e = _raises(EXIT_USAGE, launcher._validate,
                LaunchRequest(binary="/bin/true", extra_args=["-window", arg]))
    assert arg in e.message


def test_output_flags_are_allowed_in_a_shadow_folder(tmp_runtime, fs2):
    shadow = paths.runtime_root() / "shadows" / "abcd1234"
    shadow.mkdir(parents=True)
    launcher._validate(LaunchRequest(binary="/bin/true", cwd=str(shadow),
                                     extra_args=["-output_sexps", "-profile_write_file"]))
    _raises(EXIT_USAGE, launcher._validate,
            LaunchRequest(binary="/bin/true", cwd=str(shadow), extra_args=["-portable_mode"]))


def test_engine_binary_must_be_an_executable_file(tmp_runtime, fs2, tmp_path):
    _raises(EXIT_USAGE, launcher._validate, LaunchRequest(binary=str(tmp_path / "nope")))
    plain = tmp_path / "plain"
    plain.write_text("not executable")
    _raises(EXIT_USAGE, launcher._validate, LaunchRequest(binary=str(plain)))


# ---- status staleness (QA SL-10 / SF-5) and alive() cost (QA CR-13) ---------------------------

@pytest.mark.parametrize("case", [({"state": "X", "age_sec": 7.5}, 7.5, True),
                                  ({"state": "X", "age_sec": 1.0}, 1.0, False),
                                  ({"state": "X"}, None, None),   # channel without age_sec
                                  (None, None, None)])
def test_status_reports_heartbeat_age(tmp_runtime, scopes, monkeypatch, case):
    hb, age, stale = case
    s = _mk(status="running")
    monkeypatch.setattr(channel.Channel, "heartbeat", lambda self: hb)
    r = launcher.status(s.id)
    assert r["heartbeat_age_sec"] == age and r["stale"] is stale


def test_alive_checks_the_pid_before_asking_systemd(tmp_runtime, monkeypatch):
    calls = []
    monkeypatch.setattr(scope, "is_active", lambda unit: calls.append(unit) or True)
    dead = _mk(status="running", engine_pid=2 ** 22 + 12345)   # above pid_max: never exists
    assert launcher.alive(dead) is False and calls == []
    me = _mk(status="running", engine_pid=os.getpid())
    assert launcher.alive(me) and launcher.alive(me) and launcher.alive(me)
    assert calls == [me.scope]     # once per second per session, not once per call


@pytest.mark.parametrize("arg", ["-portable_mode", "-mod", "-start_mission", "-pilot"])
def test_harness_only_args_are_refused_even_in_a_shadow_folder(tmp_runtime, fs2, arg):
    shadow = paths.runtime_root() / "shadows" / "abcd1234"
    shadow.mkdir(parents=True)
    e = _raises(EXIT_USAGE, launcher._validate,
                LaunchRequest(binary="/bin/true", cwd=str(shadow), extra_args=[arg]))
    assert arg in e.message


@pytest.mark.parametrize("arg", ["-output_sexps", "-profile_write_file"])
def test_output_flags_are_refused_in_a_working_folder_outside_shadows(tmp_runtime, fs2, arg):
    # Inside the runtime root (any other cwd is refused on its own) but not a shadow folder.
    elsewhere = _mkdir(paths.runtime_root() / "work")
    e = _raises(EXIT_USAGE, launcher._validate,
                LaunchRequest(binary="/bin/true", cwd=str(elsewhere), extra_args=[arg]))
    assert arg in e.message


# ---- cancellation (fix-wave-2 R3: SL2-1 / CR2-1 / Y-2) ---------------------------------------
# SIGTERM inside fsoctl raises SystemExit(143) (contract C8); Ctrl-C raises KeyboardInterrupt.
# Neither is a HarnessError, so the launch's failure handlers never ran and the engine kept a
# session slot until RuntimeMaxSec.

def test_sigterm_during_readiness_stops_the_session(tmp_runtime, fs2, scopes, monkeypatch):
    def interrupted(self, timeout, alive):
        raise SystemExit(143)
    monkeypatch.setattr(channel.Channel, "wait_ready", interrupted)
    with pytest.raises(SystemExit):
        launcher.launch(LaunchRequest(binary="/bin/true"))
    (sess,) = session.list_sessions()
    assert scopes.stopped == [sess.scope] and session.load(sess.id).status == "stopped"


def test_interrupt_while_the_scope_starts_stops_the_session(tmp_runtime, fs2, scopes,
                                                            monkeypatch):
    def interrupted(unit, argv, env, log_path, props):
        scopes.states[unit] = "active"      # the scope came up just before the interrupt
        raise KeyboardInterrupt
    monkeypatch.setattr(scope, "start", interrupted)
    with pytest.raises(KeyboardInterrupt):
        launcher.launch(LaunchRequest(binary="/bin/true"))
    (sess,) = session.list_sessions()
    assert scopes.stopped == [sess.scope]


def test_interrupt_while_preparing_marks_the_session_failed(tmp_runtime, fs2, scopes,
                                                           tmp_path, monkeypatch):
    def interrupted(src, name, prefs):
        raise SystemExit(143)
    monkeypatch.setattr(launcher, "_copy_pilot", interrupted)
    with pytest.raises(SystemExit):
        launcher.launch(LaunchRequest(binary="/bin/true", pilot_source=str(tmp_path)))
    (sess,) = session.list_sessions()
    assert sess.status == "failed"


def test_sigterm_while_waiting_for_exit_stops_the_session(tmp_runtime, fs2, scopes, monkeypatch):
    def interrupted(seconds):
        raise SystemExit(143)
    monkeypatch.setattr(launcher.time, "sleep", interrupted)
    with pytest.raises(SystemExit):
        launcher.run_to_exit(LaunchRequest(binary="/bin/true"), timeout=30)
    (sess,) = session.list_sessions()
    assert scopes.stopped == [sess.scope]


# ---- cleanup vs. verbs staging side folders (fix-wave-2 R4: SL2-6 / CR2-10 / Y-3) ------------

def test_cleanup_never_removes_a_side_folder_younger_than_an_hour(tmp_runtime, scopes):
    # A verb stages its shadow folder / mission copy before its session exists, and may wait up
    # to a minute for launch.lock; `cleanup --older-than 0` deleted it in that gap.
    staged = _old(_mkdir(paths.runtime_root() / "fred-missions" / "abababab"), 1800)
    assert launcher.cleanup(0)["removed_folders"] == []
    assert staged.is_dir()


def test_cleanup_waits_for_launch_lock(tmp_runtime, scopes, monkeypatch):
    monkeypatch.setattr(launcher, "_LOCK_WAIT", 0.3)
    _mk(status="exited")
    with open(paths.runtime_root() / "launch.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _raises(EXIT_TIMEOUT, launcher.cleanup, 0)
    assert len(launcher.cleanup(0)["removed"]) == 1


# ---- extra-argument / folder refusals, round 2 (SA2-2 / CR2-3 / Y-1) ---------------------------

@pytest.mark.parametrize("arg", ["-PORTABLE_MODE", "-Mod", "-OUTPUT_SEXPS", "-Pilot",
                                 "-get_flags", "-GET_FLAGS", "-controlconfig_tbl"])
def test_flag_checks_ignore_case_and_cover_more_writers(tmp_runtime, fs2, arg):
    # FSO matches flags with stricmp (cmdline.cpp:822), so -MOD is -mod to the engine.
    # -get_flags writes flags.lch and -controlconfig_tbl writes controlconfigdefaults.tbl into the
    # working folder.
    e = _raises(EXIT_USAGE, launcher._validate,
                LaunchRequest(binary="/bin/true", extra_args=[arg]))
    assert arg in e.message


def test_new_writers_are_allowed_in_a_shadow_folder(tmp_runtime, fs2):
    shadow = _mkdir(paths.runtime_root() / "shadows" / "abcd1234")
    launcher._validate(LaunchRequest(binary="/bin/true", cwd=str(shadow),
                                     extra_args=["-GET_FLAGS", "-controlconfig_tbl"]))


def test_a_working_folder_outside_the_runtime_root_is_refused(tmp_runtime, fs2, tmp_path):
    e = _raises(EXIT_USAGE, launcher._validate,
                LaunchRequest(binary="/bin/true", cwd=str(tmp_path)))
    assert str(tmp_path) in e.message
    launcher._validate(LaunchRequest(binary="/bin/true",
                                     cwd=str(_mkdir(paths.runtime_root() / "shadows" / "ab"))))


@pytest.mark.parametrize("mod", ["../evil", "/abs/mod", "a/../b", "a/", "..", ".", ""])
def test_mod_names_must_be_folder_paths_inside_fs2path(tmp_runtime, fs2, mod):
    e = _raises(EXIT_USAGE, launcher._validate,
                LaunchRequest(binary="/bin/true", mods=["MVPS-4.7.3", mod]))
    assert repr(mod) in e.message


def test_capacity_counts_a_scope_until_it_is_gone(tmp_runtime, scopes, monkeypatch):
    # Y-6: a stopping ("deactivating") scope still holds its engine and Xvfb, so it still takes
    # a slot; only a gone scope frees one.
    monkeypatch.setenv("FSO_HARNESS_MAX_SESSIONS", "1")
    s = _mk(status="stopped")
    scopes.states[s.scope] = "deactivating"
    _raises(EXIT_REFUSED, launcher.check_capacity)
    scopes.states[s.scope] = "inactive"
    assert launcher.check_capacity() == []


def test_stop_still_stops_the_scope_when_cleanup_removes_the_folder_mid_stop(tmp_runtime, scopes,
                                                                            monkeypatch):
    # YK-3: the folder can vanish between session.load and the stop marker (a concurrent
    # cleanup); FileNotFoundError escaped and the live scope was never stopped.
    s = _mk(status="running")
    scopes.states[s.scope] = "active"
    real_load = session.load

    def load_then_vanish(sid):
        got = real_load(sid)
        shutil.rmtree(session.run_dir(got))
        return got
    monkeypatch.setattr(launcher.session, "load", load_then_vanish)
    r = launcher.stop(s.id)
    assert scopes.stopped == [s.scope] and r["status"] == "stopped" and r["note"]


def test_stop_reports_a_folder_removed_after_the_scope_stopped(tmp_runtime, scopes, monkeypatch):
    s = _mk(status="running")
    scopes.states[s.scope] = "active"
    real_stop = scope.stop

    def stop_then_vanish(unit, timeout=20):
        real_stop(unit, timeout)
        shutil.rmtree(session.run_dir(s))
    monkeypatch.setattr(scope, "stop", stop_then_vanish)
    r = launcher.stop(s.id)
    assert scopes.stopped == [s.scope] and r["status"] == "stopped" and r["note"]


def test_cli_cleanup_defaults_to_ten_minutes():
    # YK-5: `fsoctl cleanup` with no flag deleted a just-failed session's logs at once.
    assert cli.build_parser().parse_args(["cleanup"]).older_than == 600


# ---- runner-first stop (SM1-01 demo finding 3, 2026-10-12) -----------------------------------
# A scope stop SIGTERMs Xvfb at the same moment as the engine; the engine then hit an X I/O
# error mid-frame, Xlib called exit(), and exit-time teardown aborted (SIGABRT and a core dump on
# every stop). The runner already reaps the engine before it ends Xvfb, so stop() asks it first.

def _set_runner(s, pid):
    session.update(s.id, lambda x: setattr(x, "runner_pid", pid))


_SLOW_RUNNER = ("import signal, sys, time\n"
                "def bye(n, f):\n    time.sleep(0.5)\n    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, bye)\nprint('ready', flush=True)\ntime.sleep(30)\n")


@pytest.mark.real_scope    # signals or reads the group of its own child process (issue #87)
def test_stop_ends_the_runner_before_stopping_the_scope(tmp_runtime, scopes, monkeypatch):
    # The stand-in runner takes 0.5 s to exit after SIGTERM (like a real one reaping its engine):
    # the scope stop must wait for it, and must not wait the whole 25 s either (QA TA-2, MU-5).
    proc = subprocess.Popen([sys.executable, "-c", _SLOW_RUNNER], stdout=subprocess.PIPE,
                            text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        s = _mk(status="running")
        _set_runner(s, proc.pid)
        scopes.states[s.scope] = "active"
        asked = []

        def in_scope(pid, unit):
            asked.append(unit)
            return pid == proc.pid and proc.poll() is None
        monkeypatch.setattr(launcher.procs, "in_group", in_scope)
        seen = []

        def stop(unit, timeout=20):
            seen.append(proc.poll())          # the runner must already be gone here
            scopes.states[unit] = "inactive"
        monkeypatch.setattr(scope, "stop", stop)
        t0 = time.monotonic()
        r = launcher.stop(s.id)
        assert time.monotonic() - t0 < 5
        assert seen == [0] and r["runner_first"] == "ok"
        assert set(asked) == {s.scope}
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.real_scope    # signals or reads the group of its own child process (issue #87)
def test_stop_leaves_a_pid_outside_the_scope_alone(tmp_runtime, scopes):
    # runner_pid is stored; after a reboot or a long gap the number can belong to anyone.
    proc = subprocess.Popen(["sleep", "30"])
    try:
        s = _mk(status="running")
        _set_runner(s, proc.pid)              # real _in_scope: this sleep is not in the scope
        scopes.states[s.scope] = "active"
        r = launcher.stop(s.id)
        assert proc.poll() is None and scopes.stopped == [s.scope]
        assert r["runner_first"].startswith("skipped:")
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.real_scope    # signals or reads the group of its own child process (issue #87)
def test_stop_waits_a_bounded_time_for_a_runner_that_ignores_sigterm(tmp_runtime, scopes,
                                                                       monkeypatch, capsys):
    code = ("import signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\ntime.sleep(30)\n")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "ready"
        s = _mk(status="running")
        _set_runner(s, proc.pid)
        scopes.states[s.scope] = "active"
        monkeypatch.setattr(launcher.procs, "in_group", lambda pid, unit: True)
        monkeypatch.setattr(launcher, "_RUNNER_EXIT_WAIT", 0.3)
        t0 = time.monotonic()
        r = launcher.stop(s.id)
        assert time.monotonic() - t0 < 5 and scopes.stopped == [s.scope]   # backstop still ran
        assert r["runner_first"] == "timeout"     # the fallback is reported (QA CR-5/SL-4)
        err = capsys.readouterr().err
        assert "did not exit within" in err and "leave a core dump" in err
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.parametrize("text,expected", [
    ("0::/user.slice/app.slice/fso-harness-sab12.scope\n", True),
    ("0::/user.slice/app.slice/fso-harness-sab123.scope\n", False),
    ("0::/user.slice/user-1000.slice/session-2.scope\n", False),
])
def test_cgroup_scope_match_is_exact(text, expected):
    assert linux_procs._cgroup_has_scope(text, "fso-harness-sab12") is expected



@pytest.mark.real_scope    # the real ask_stop, with os.kill stubbed (issue #87)
def test_stop_survives_a_runner_it_may_not_signal(tmp_runtime, scopes, monkeypatch):
    # QA TA-3: os.kill raising PermissionError must not keep the scope from being stopped.
    s = _mk(status="running")
    _set_runner(s, 4242)
    scopes.states[s.scope] = "active"
    monkeypatch.setattr(launcher.procs, "in_group", lambda pid, unit: True)

    def deny(pid, sig):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(launcher.os, "kill", deny)
    r = launcher.stop(s.id)
    assert scopes.stopped == [s.scope] and r["status"] == "stopped"
    assert r["runner_first"] == "skipped:Operation not permitted"


@pytest.mark.parametrize("stat_text, gone", [
    ("123 (fs2 open) S 1 2 3", False),
    ("123 (a) Z (b) R 1 2 3", False),     # the name itself contains ") Z (": field 3 is R
    ("123 (sleep) Z 1 2 3", True),
])
def test_gone_reads_the_state_after_the_last_paren(tmp_path, monkeypatch, stat_text, gone):
    proc_dir = tmp_path / "123"
    proc_dir.mkdir()
    (proc_dir / "stat").write_text(stat_text)
    real_path = linux_procs.Path
    monkeypatch.setattr(linux_procs, "Path",
                        lambda p: real_path(str(p).replace("/proc", str(tmp_path), 1)))
    assert launcher.procs.gone(123) is gone


@pytest.mark.real_scope    # the real in_group, on a pid that does not exist (issue #87)
def test_gone_and_in_scope_on_a_pid_that_does_not_exist():
    # QA MU-2/MU-4: a missing pid is gone, and never "in scope" (it must not be signalled).
    missing = 2 ** 22 + 7          # above the kernel's pid_max ceiling (4194304)
    assert launcher.procs.gone(missing) is True
    assert launcher.procs.in_group(missing, "fso-harness-sab12") is False


@pytest.mark.real_scope    # the real in_group, on this test's own process (issue #87)
def test_in_scope_matches_this_process_in_its_own_scope():
    # QA MU-4: the positive path, on whatever cgroup this test runs in.
    last = Path("/proc/self/cgroup").read_text().splitlines()[-1].rsplit("/", 1)[-1]
    if not last.endswith(".scope"):
        pytest.skip(f"this test is not running inside a scope ({last})")
    assert launcher.procs.in_group(os.getpid(), last.removesuffix(".scope")) is True


def test_stop_timings_cover_the_runner_and_the_runtime_backstop():
    # QA TA-4/SL-2: the stop waits long enough for a polite reap; the scope's RuntimeMaxSec
    # backstop is later than the runner's worst-case reap (20 s polite + 20 s after SIGKILL).
    assert launcher._RUNNER_EXIT_WAIT > runner._REAP_TIMEOUT
    assert launcher.RUNTIME_BACKSTOP_SEC > 2 * runner._REAP_TIMEOUT


def test_stop_stops_waiting_when_the_pid_leaves_the_scope(tmp_runtime, scopes, monkeypatch):
    # QA CR-7: once the pid no longer names a process in the scope (reaped and reused), the
    # runner is gone as far as stop is concerned; waiting out the full deadline would be wrong.
    s = _mk(status="running")
    _set_runner(s, 4242)
    scopes.states[s.scope] = "active"
    answers = iter([True])           # in scope when checked before the signal, then not
    monkeypatch.setattr(launcher.procs, "in_group", lambda pid, unit: next(answers, False))
    monkeypatch.setattr(launcher.procs, "gone", lambda pid: False)     # the pid is alive (reused)
    monkeypatch.setattr(launcher.os, "kill", lambda pid, sig: None)
    # the wait loop is the subject, not ask_stop (#87 W87-1: no real_scope mark needed)
    monkeypatch.setattr(launcher.procs, "ask_stop", lambda sess: None)
    monkeypatch.setattr(launcher, "_RUNNER_EXIT_WAIT", 0.5)
    assert launcher.stop(s.id)["runner_first"] == "ok"


@pytest.mark.parametrize("runtime", [0, -5])
def test_launch_refuses_a_runtime_below_one_second(tmp_runtime, fs2, scopes, runtime):
    # QA XFK-2: every session keeps a hard runtime cap; 0 was never "unlimited".
    e = _raises(EXIT_USAGE, launcher.launch, LaunchRequest(binary="/bin/true", runtime_sec=runtime))
    assert "runtime" in e.message
    assert session.list_sessions() == []


def test_stop_without_a_session_folder_reports_runner_first(tmp_runtime, scopes):
    # QA XFK-4: the degraded paths carry the same key as the normal one.
    s = _mk(status="running")
    scopes.states[s.scope] = "active"
    shutil.rmtree(session.run_dir(s))
    assert launcher.stop(s.id)["runner_first"].startswith("skipped:")



def test_launch_records_and_reports_the_display_choice(tmp_runtime, fs2, scopes, monkeypatch):
    # QA TA-4: nothing checked that the choice reached the record and the launch result.
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.display, "choose",
                        lambda *a: ("xvfb", "Xvfb (software OpenGL): weston not installed"))
    r = launcher.launch(LaunchRequest(binary="/bin/true"))
    assert r["display_server"] == "xvfb"
    assert "Xvfb (software OpenGL): weston not installed" in r["warnings"]
    assert "gl_renderer" in r
    sess = session.load(r["id"])
    assert (sess.display_server, sess.display_note) == (
        "xvfb", "Xvfb (software OpenGL): weston not installed")


def test_a_campaign_resume_launch_keeps_its_source_and_its_pilot(tmp_runtime, fs2, scopes,
                                                               monkeypatch):
    # issue #68 QA FR-7: the launch path itself passes --pilot-source to the automatic cleanup,
    # keeps the copied pilot in pilot-at-launch, and warns when no campaign save was copied.
    old = _aged(2, status="stopped", ended_by="stop")
    players = session.prefs_dir(old) / "data" / "players"
    players.mkdir(parents=True)
    (players / "Camp.json").write_bytes(b"{}")
    seen = {}
    real = launcher._cleanup_locked

    def spy(*a, **kw):
        seen["keep"] = kw.get("keep")
        return real(*a, **kw)
    monkeypatch.setattr(launcher, "_cleanup_locked", spy)
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries", lambda pid: "")
    r = launcher.launch(LaunchRequest(binary="/bin/true", campaign="FreeSpace2",
                                      pilot_mode="existing", pilot_name="Camp",
                                      pilot_source=str(players)))
    assert seen["keep"] == str(players)
    assert old.id in {s.id for s in session.list_sessions()}, "the day-old source was kept"
    kept = session.run_dir(session.load(r["id"])) / launcher.PILOT_AT_LAUNCH
    assert (kept / "Camp.json").read_bytes() == b"{}"
    assert any("no saved FreeSpace2 campaign" in w for w in r["warnings"]), r["warnings"]
    assert not any("still running" in w for w in r["warnings"]), "a stopped source is fine"


def test_a_launch_from_a_running_session_s_pilot_says_so(tmp_runtime, fs2, scopes, monkeypatch):
    # issue #75 QA TA-1/CR-4: the note reaches the launch reply
    old = _aged(2, status="stopped", ended_by="stop")
    players = session.prefs_dir(old) / "data" / "players"
    players.mkdir(parents=True)
    (players / "Camp.json").write_bytes(b"{}")
    real = launcher.alive
    monkeypatch.setattr(launcher, "alive", lambda s, _r=real: s.id == old.id or _r(s))
    hb = {"state": "GS_STATE_MAIN_MENU", "errors": 0, "last_error": None, "switches": {}}
    monkeypatch.setattr(channel.Channel, "wait_ready", lambda self, timeout, alive: hb)
    monkeypatch.setattr(launcher.procs, "loaded_libraries", lambda pid: "")
    r = launcher.launch(LaunchRequest(binary="/bin/true", campaign="FreeSpace2",
                                      pilot_mode="existing", pilot_name="Camp",
                                      pilot_source=str(players)))
    assert any(f"session {old.id}, which is still running" in w for w in r["warnings"]), r


def test_the_live_source_note_comes_before_the_copy_and_survives_a_failed_launch(
        tmp_runtime, fs2, scopes, monkeypatch):
    # issue #75 QA WP-4: asked before the copy; WP-3: a failed launch keeps it
    old = _aged(2, status="stopped", ended_by="stop")
    players = session.prefs_dir(old) / "data" / "players"
    players.mkdir(parents=True)
    (players / "Camp.json").write_bytes(b"{}")
    real = launcher.alive
    monkeypatch.setattr(launcher, "alive", lambda s, _r=real: s.id == old.id or _r(s))
    order = []
    note, copy = launcher._live_source_note, launcher._copy_pilot
    monkeypatch.setattr(launcher, "_live_source_note",
                        lambda req: order.append("note") or note(req))
    monkeypatch.setattr(launcher, "_copy_pilot",
                        lambda *a, **k: order.append("copy") or copy(*a, **k))

    def never_ready(self, timeout, alive):
        raise HarnessError(EXIT_TIMEOUT, "not ready", "x")
    monkeypatch.setattr(channel.Channel, "wait_ready", never_ready)
    with pytest.raises(HarnessError) as e:
        launcher.launch(LaunchRequest(binary="/bin/true", campaign="FreeSpace2",
                                      pilot_mode="existing", pilot_name="Camp",
                                      pilot_source=str(players)))
    assert order == ["note", "copy"], order
    assert any("still running" in w for w in e.value.details.get("launch_warnings", [])), \
        e.value.details
    # the OSError branch keeps it too, and so does a failure inside _start (QA FRW-1, FRW-2)
    def os_fail(self, timeout, alive):
        raise OSError("gone")
    monkeypatch.setattr(channel.Channel, "wait_ready", os_fail)
    monkeypatch.setattr(launcher, "_copy_pilot", copy)
    for broken in (None, "copy"):
        if broken:
            def no_copy(*a, **k):
                raise HarnessError(EXIT_LAUNCH, "Camp.json could not be read", "x")
            monkeypatch.setattr(launcher, "_copy_pilot", no_copy)
        with pytest.raises(HarnessError) as e:
            launcher.launch(LaunchRequest(binary="/bin/true", campaign="FreeSpace2",
                                          pilot_mode="existing", pilot_name="Camp",
                                          pilot_source=str(players)))
        assert any("still running" in w for w in e.value.details.get("launch_warnings", [])), \
            (broken, e.value.details)


def test_stop_asks_for_the_closing_look_first(tmp_runtime, scopes, monkeypatch):
    # issue #32 item 11: stop's SIGTERM runs no engine code, so the last second is compared first.
    s = _mk(status="running", switches={"observe": 1})
    order = []
    monkeypatch.setattr(launcher, "_closing_look", lambda sess: order.append("look") or "looked")
    real_touch = Path.touch
    monkeypatch.setattr(Path, "touch", lambda self, *a, **k: order.append("marker")
                        or real_touch(self, *a, **k))
    monkeypatch.setattr(launcher, "_stop_runner_first",
                        lambda sess: order.append("runner") or "stopped")
    out = launcher.stop(s.id)
    # before the marker: on Windows the runner closes the engine when it sees it (QA CR-3)
    assert order[:3] == ["look", "marker", "runner"] and out["closing_look"] == "looked"


def test_closing_look_is_bounded_and_never_stops_a_stop(tmp_runtime, monkeypatch):
    sent = []

    def send(self, cmd, args=None, timeout=10.0, alive=None):
        sent.append((cmd, timeout))
        raise HarnessError(EXIT_TIMEOUT, "no reply", "h")
    monkeypatch.setattr(channel.Channel, "send", send)
    monkeypatch.setattr(channel.Channel, "heartbeat", lambda self: {"age_sec": 0.1})
    monkeypatch.setattr(launcher, "alive", lambda sess: True)
    s = _mk(status="running", switches={"observe": 1})
    assert launcher._closing_look(s) == "failed: no reply"
    assert sent == [("closing_look", launcher._CLOSING_LOOK_SEC)]
    for skip in (_mk(status="running", switches={}),
                 _mk(kind="qtfred", status="running", switches={"observe": 1}),
                 _mk(status="starting", switches={"observe": 1}),   # no bridge yet (QA CR-10)
                 _mk(status="exited", switches={"observe": 1})):
        assert launcher._closing_look(skip).startswith("skipped")
    assert len(sent) == 1, "no look without the command, for qtFRED, starting or ended sessions"


def test_closing_look_survives_any_error_and_says_what_happened(tmp_runtime, monkeypatch):
    # QA XFA-1: a scope query that times out raises outside HarnessError; QA CR-7: stop says.
    s = _mk(status="running", switches={"observe": 1})

    def boom(sess):
        raise subprocess.TimeoutExpired("systemctl", 5)
    monkeypatch.setattr(launcher, "alive", boom)
    assert launcher._closing_look(s).startswith("failed:")
    monkeypatch.setattr(launcher, "alive", lambda sess: True)
    monkeypatch.setattr(channel.Channel, "heartbeat", lambda self: {"age_sec": 0.1})
    for reply, said in (({"looked": False, "failed": "Lua: boom"}, "failed: Lua: boom"),  # FR-2
                        ({"looked": True, "saved": False, "full": True},
                         "looked; the on-disk event log was already full, so these records were "
                         "not saved"),                                                # QA FR2-4
                        ({"looked": True, "saved": True}, "looked"),
                        ({"looked": True, "saved": True, "trace_saved": False},
                         "looked, but the trace's last checkpoints could not be written"),  # #14
                        ({"looked": True, "saved": False, "trace_saved": False},
                         "looked, but the event log could not be written; the trace's last "
                         "checkpoints could not be written either"),            # QA WP14-11
                        ({"looked": True, "saved": False}, "looked, but the event log could not "
                                                          "be written"),
                        ({"looked": False, "why": "x"}, "not needed: x")):
        monkeypatch.setattr(channel.Channel, "send", lambda self, *a, _r=reply, **k: _r)
        assert launcher._closing_look(s) == said


def test_closing_look_is_not_journaled(tmp_runtime):
    # QA CR-2/SL-1/XFA-6: replay would re-issue it into a run that goes on.
    from fsoctl import record  # noqa: PLC0415 - only this test needs it
    assert "closing_look" in record.UNJOURNALED


def test_a_bridge_that_is_not_answering_is_not_asked(tmp_runtime, monkeypatch):
    # issue #32 QA FR2-2: a hung or loading engine costs stop no 5 s
    s = _mk(status="running", switches={"observe": 1})
    monkeypatch.setattr(launcher, "alive", lambda sess: True)
    monkeypatch.setattr(channel.Channel, "send",
                        lambda *a, **k: pytest.fail("asked a stale bridge"))
    for hb in (None, {"age_sec": channel.STALE_SEC + 1}):
        monkeypatch.setattr(channel.Channel, "heartbeat", lambda self, _hb=hb: _hb)
        assert launcher._closing_look(s).startswith("skipped: the bridge is not answering")
