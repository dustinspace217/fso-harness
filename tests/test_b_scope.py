"""scope.stop on a scope that will not die politely (QA SL-4 / CR-1 / SF-4), and scope states.

The tests marked needs_systemd start REAL systemd user scopes, so they are the live_systemd tier and
not in the default run, which cannot reach systemd (tests/seal.py). They never touch the game
folder and use a slice of the test process's own (conftest own_slice). Each scope is bounded by
RuntimeMaxSec=60.
"""
import os
import re
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from fsoctl import build, scope, session
from fsoctl.errors import EXIT_ENGINE, EXIT_LAUNCH, EXIT_REFUSED, EXIT_TIMEOUT, HarnessError
from tests import conftest, seal

# these test the scope functions themselves (issue #87's tripwire leaves them alone)
pytestmark = pytest.mark.real_scope
_LOCK_DIR = scope._lock_dir         # the real one: conftest's own_slice replaces it in every test


def _user_manager_up() -> bool:
    """True if systemd-run exists and a user manager answers (QA TA2-12). `is-system-running`
    prints "offline" when it cannot connect and a state word ("running", ...) otherwise."""
    if shutil.which("systemd-run") is None:
        return False
    r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True,
                       text=True, timeout=10, check=False)
    return r.stdout.strip() not in ("", "offline")


@pytest.fixture
def user_manager():
    """Fail where no user manager answers. Asked when the test runs, not at import: only then is
    the seal lifted. WHY not skip: these run only when asked for, and a skip would also be what a
    seal that no longer lifts looks like: a green run that tested nothing."""
    if not _user_manager_up():
        pytest.fail(f"no systemd user manager answers in {os.environ.get('XDG_RUNTIME_DIR')}")


def needs_systemd(test):
    """Mark `test` as one that starts real scopes (live_systemd)."""
    return pytest.mark.live_systemd(pytest.mark.usefixtures("user_manager")(test))


@needs_systemd
def test_stop_kills_a_scope_that_ignores_sigterm(tmp_path):
    # `trap "" TERM` makes the shell ignore SIGTERM, and an ignored signal stays ignored across
    # exec, so `sleep` ignores it too: the scope's polite stop can never finish. The user
    # manager's stop timeout here is 45 s (DefaultTimeoutStopUSec), longer than ours.
    unit = f"fso-harness-btest{os.getpid()}"
    proc = None
    try:
        proc = scope.start(unit, ["sh", "-c", 'trap "" TERM; sleep 300'], dict(os.environ),
                           tmp_path / "log", scope.caps(runtime_sec=60))
        scope.stop(unit, timeout=2)
        assert scope.is_gone(unit)
    finally:
        subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"],
                       capture_output=True, timeout=10, check=False)
        if proc is not None:
            proc.wait(timeout=10)    # reap it: no zombie, no ResourceWarning (QA TA2-12)


@pytest.mark.parametrize("state, gone", [("inactive", True), ("failed", True),
                                         ("unknown", True), ("active", False),
                                         ("deactivating", False), ("activating", False)])
def test_is_gone_counts_only_finished_states(monkeypatch, state, gone):
    # A scope that is still shutting down ("deactivating") still holds the engine, Xvfb and the
    # run folder's files open; cleanup must not treat it as gone (QA SL-2).
    monkeypatch.setattr(scope, "state", lambda unit: state)
    assert scope.is_gone("u") is gone


def test_stop_raises_when_the_scope_survives_sigkill(monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scope, "state", lambda unit: "active")
    monkeypatch.setattr(scope.subprocess, "run", fake_run)
    monkeypatch.setattr(scope, "_KILL_WAIT", 0.2)
    with pytest.raises(HarnessError) as e:
        scope.stop("u", timeout=1)
    assert e.value.code == EXIT_ENGINE
    assert "u" in e.value.message and e.value.hint
    assert any("--signal=SIGKILL" in c for c in calls)


def test_stop_escalates_when_systemctl_stop_times_out(monkeypatch):
    # Python's subprocess timeout must never escape as a traceback (it replaced EXIT_TIMEOUT in
    # launch's error path before this fix).
    states = iter(["active", "deactivating", "inactive"])
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if "stop" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(scope, "state", lambda unit: next(states))
    monkeypatch.setattr(scope.subprocess, "run", fake_run)
    scope.stop("u", timeout=1)
    assert any("--signal=SIGKILL" in c for c in calls)


def test_stop_on_a_gone_scope_runs_nothing(monkeypatch):
    monkeypatch.setattr(scope, "state", lambda unit: "inactive")
    monkeypatch.setattr(scope.subprocess, "run", lambda *a, **k: pytest.fail("ran systemctl"))
    scope.stop("u")


def test_active_units_lists_harness_scopes_from_systemd(monkeypatch):
    out = ("fso-harness-s1a2b3c4d.scope loaded active running [systemd-run] /usr/bin/python3\n"
           "fso-harness-s99990000.scope loaded deactivating stop-sigterm [systemd-run] x\n")
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
    monkeypatch.setattr(scope.subprocess, "run", fake_run)
    assert scope.active_units() == ["fso-harness-s1a2b3c4d.scope", "fso-harness-s99990000.scope"]
    assert "--state=active,activating,deactivating" in calls[0]


def test_active_units_fails_loudly_when_systemctl_does(monkeypatch):
    monkeypatch.setattr(scope.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, stdout="", stderr="Failed to connect to bus"))
    with pytest.raises(HarnessError) as e:
        scope.active_units()
    assert e.value.code == EXIT_LAUNCH and "bus" in e.value.message and e.value.hint


# ---- the limit all harness scopes share (issue #98) ----

GB = 1024 ** 2      # in KiB, as /proc/meminfo and MemoryMax=...K count


def _systemctl(monkeypatch, group="/user.slice/x.slice", show=0, sets=0):
    """Stand in for systemctl: `show` answers `group` and ends with code `show`, `set-property`
    ends with code `sets`. Returns the commands it was given."""
    asked = []

    def run(cmd, **kw):
        asked.append(cmd)
        code = show if "show" in cmd else sets
        return subprocess.CompletedProcess(cmd, code, "" if code else group + "\n",
                                           "Failed to connect to bus" if code else "")
    monkeypatch.setattr(scope.subprocess, "run", run)
    return asked


@pytest.mark.parametrize("held, kept, free, limit", [
    (0, 0, 36 * GB, 28 * GB),                   # the desktop keeps 8 GB
    (20 * GB, 20 * GB, 16 * GB, 28 * GB),       # what runs already is in it: the same 28 GB
    (20 * GB, 5 * GB, 16 * GB, 20 * GB)])       # never under what cannot be dropped at once
def test_the_shared_limit_is_what_is_held_plus_what_is_free_less_the_reserve(monkeypatch, held,
                                                                             kept, free, limit):
    asked = _systemctl(monkeypatch)
    monkeypatch.setattr(scope, "_slice_held_kb", lambda: (held, kept))
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: free)
    cmd = scope.command("fso-harness-s1", ["TasksMax=9", "MemoryMax=1K"])
    assert asked == [["systemctl", "--user", "set-property", "--runtime", scope.SLICE,
                      f"MemoryMax={limit}K"]]
    assert cmd == ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                   f"--slice={scope.SLICE}", "--unit", "fso-harness-s1", "-p", "TasksMax=9",
                   "-p", "MemoryMax=1K"]


def test_nothing_starts_without_room_and_the_limit_stays_as_it_was(monkeypatch):
    # a build or a match holder started now would leave every live run a tight limit for good
    asked = _systemctl(monkeypatch, "")
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: 9 * GB)
    with pytest.raises(HarnessError) as e:
        scope.command("fso-harness-build-1", [])
    assert e.value.code == EXIT_REFUSED
    assert "9 GB available" in e.value.message
    assert not [c for c in asked if "set-property" in c]


def test_a_run_that_grows_while_the_limit_is_worked_out_makes_it_smaller(monkeypatch):
    # 10 GB move from "free" to "held" between the two readings
    now = {"held": 4 * GB, "free": 24 * GB}

    def grow(answer):
        now.update(held=14 * GB, free=14 * GB)
        return answer
    asked = _systemctl(monkeypatch)
    monkeypatch.setattr(scope, "_slice_held_kb", lambda: grow((now["held"], now["held"])))
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: grow(now["free"]))
    scope.command("u", [])
    assert asked[-1][-1] == f"MemoryMax={10 * GB}K"     # read the other way round: 30 GB


def test_the_floor_holds_when_what_is_free_drops_after_the_check(monkeypatch):
    asked = _systemctl(monkeypatch, "")
    free = iter([11 * GB, 7 * GB])
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: next(free))
    scope.command("u", [])
    assert asked[-1][-1] == f"MemoryMax={2 * GB}K"


def test_two_starts_do_not_set_the_limit_at_once(monkeypatch, tmp_path):
    # the lock is the user's, not a runtime root's: another checkout's start waits for it too
    asked = _systemctl(monkeypatch, "")
    monkeypatch.setattr(scope, "_LOCK_WAIT", 0.1)
    with session.file_lock(tmp_path / "fso-harness-memory.lock", 1), \
            pytest.raises(HarnessError) as e:
        scope.command("u", [])
    assert e.value.code == EXIT_TIMEOUT
    assert asked == []
    scope.command("u", [])
    assert len(asked) == 2


def test_the_lock_is_in_the_users_runtime_folder(monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/7")
    assert _LOCK_DIR() == Path("/run/user/7")


@pytest.mark.parametrize("fails", [{"show": 1}, {"sets": 1}])
def test_no_run_starts_without_the_shared_limit(monkeypatch, tmp_path, fails):
    asked = _systemctl(monkeypatch, "", **fails)
    monkeypatch.setattr(scope.subprocess, "Popen", lambda *a, **kw: pytest.fail("started"))
    with pytest.raises(HarnessError) as e:
        scope.start("u", [sys.executable], dict(os.environ), tmp_path / "log", [])
    assert e.value.code == EXIT_LAUNCH
    assert "Failed to connect to bus" in e.value.message
    assert len(asked) == (1 if "show" in fails else 2)      # nothing set on a failed question


def _group(tmp_path, monkeypatch, stat):
    (tmp_path / "x.slice").mkdir()
    (tmp_path / "x.slice" / "memory.current").write_text(f"{900 * 1024}\n")
    (tmp_path / "x.slice" / "memory.stat").write_text(stat)
    monkeypatch.setattr(scope, "_CGROUPS", tmp_path)
    _systemctl(monkeypatch, "/x.slice")


def test_what_the_slice_holds_is_read_with_and_without_what_the_kernel_gives_back(monkeypatch,
                                                                                  tmp_path):
    _group(tmp_path, monkeypatch, f"anon 1\ninactive_file {300 * 1024}\nshmem {90 * 1024}\n"
                                  f"active_file {100 * 1024}\nslab_reclaimable {50 * 1024}\n"
                                  f"file_dirty {70 * 1024}\nfile_writeback {30 * 1024}\n")
    assert scope._slice_held_kb() == (550, 450)     # 350 of the cache is on disk: it can go
    asked = _systemctl(monkeypatch, "/x.slice")
    scope._slice_held_kb()
    assert asked == [["systemctl", "--user", "show", scope.SLICE, "-p", "ControlGroup", "--value"]]
    _systemctl(monkeypatch, "/gone.slice")          # ended between the two questions
    assert scope._slice_held_kb() == (0, 0)
    _systemctl(monkeypatch, "")                     # none runs
    assert scope._slice_held_kb() == (0, 0)


def test_a_slice_that_cannot_be_read_is_not_taken_for_an_empty_one(monkeypatch, tmp_path):
    _group(tmp_path, monkeypatch, "anon 1\n")       # not what the kernel writes
    with pytest.raises(HarnessError) as e:
        scope._slice_held_kb()
    assert e.value.code == EXIT_LAUNCH
    (tmp_path / "x.slice" / "memory.stat").unlink()
    (tmp_path / "x.slice" / "memory.stat").mkdir()  # an error that is not "it went"
    with pytest.raises(HarnessError):
        scope._slice_held_kb()


def test_the_real_slice_is_inside_app_slice_and_no_unit_test_uses_it():
    text = Path(scope.__file__).read_text(encoding="utf-8")
    (name,) = re.findall(r'^SLICE = "(.*)"$', text, re.M)
    # one dash: a child of app.slice, not of a slice of ours that nothing limits
    assert re.fullmatch(r"app-[a-z]+\.slice", name)
    assert name != scope.SLICE


def test_only_scope_py_builds_a_systemd_run_command():
    root = Path(scope.__file__).parent
    # as the first word of a command's list; asking whether the program exists is no command
    found = [p.name for p in root.rglob("*.py")
             if re.search(r"""\[\s*["']systemd-run["']""", p.read_text(encoding="utf-8"))]
    assert found == ["scope.py"]


@needs_systemd
def test_a_build_runs_as_a_first_victim_and_in_the_shared_slice(tmp_path):
    # the real command build.py makes, around a program that says where it is
    say = "print(open('/proc/self/oom_score_adj').read(), open('/proc/self/cgroup').read())"
    r = subprocess.run([*scope.command(f"fso-harness-btest{os.getpid()}v", ["RuntimeMaxSec=60"]),
                        *build._FIRST_VICTIM, sys.executable, "-c", say], capture_output=True,
                       text=True, timeout=30, check=True)
    assert r.stdout.split()[0] == "1000"
    assert f"/app.slice/{scope.SLICE}/" in r.stdout


@needs_systemd
@pytest.mark.memcap
def test_past_the_shared_limit_the_run_that_grew_goes_and_the_small_one_stays(monkeypatch,
                                                                              tmp_path):
    # Real systemd, small numbers: each scope is well inside its own ceiling, the two are not
    # inside the limit they share. The second is started as a build is, the first as a session.
    monkeypatch.setattr(scope, "_MEM_RESERVE_KB", 0)
    monkeypatch.setattr(scope, "_MEM_FLOOR_KB", 0)
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: 200 * 1024)
    hold = ("import sys, time; time.sleep(1); b = b'x' * (int(sys.argv[1]) << 20); "
            "print('holds', flush=True); time.sleep(30)")
    units = [f"fso-harness-btest{os.getpid()}{c}" for c in "ab"]
    procs = []
    try:
        for unit, size in zip(units, ("40", "300"), strict=True):
            procs.append(scope.start(unit, [*build._FIRST_VICTIM, sys.executable, "-c", hold, size],
                                     dict(os.environ), tmp_path / unit,
                                     ["MemoryMax=400M", "MemorySwapMax=0", "RuntimeMaxSec=60"]))
            if unit == units[0]:
                _until(lambda: "holds" in (tmp_path / units[0]).read_text())
                assert 40 * 1024 <= scope._slice_held_kb()[1] < 100 * 1024
        _until(lambda: procs[1].poll() is not None)
        assert procs[1].poll() == -9
        assert procs[0].poll() is None
        assert "holds" not in (tmp_path / units[1]).read_text()
    finally:
        for unit in units:
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"],
                           capture_output=True, timeout=10, check=False)
        for p in procs:
            p.wait(timeout=10)


def _reloads() -> str:
    """When the user's systemd last read its units: any reload moves it (manager.c,
    manager_reloading_start; checked in 262.2)."""
    return subprocess.run(["systemctl", "--user", "show", "-p", "UnitsLoadTimestampMonotonic"],
                          capture_output=True, text=True, timeout=10, check=True).stdout


@needs_systemd
def test_a_scopes_whole_life_and_its_cleanup_never_make_systemd_reload(tmp_path):
    # what logged the user out on 2026-12-21, asked of the real systemd: limit, start, stop, forget
    before, unit = _reloads(), f"fso-harness-btest{os.getpid()}r"
    proc = scope.start(unit, ["sleep", "60"], dict(os.environ), tmp_path / "log",
                       ["RuntimeMaxSec=60"])
    limit = Path(seal.real_runtime_dir()) / "systemd" / "user.control" / f"{scope.SLICE}.d"
    try:
        assert list(limit.iterdir())              # so this is the folder systemd uses
        assert scope.is_active(unit)
        # the verbs of SAFE_VERBS that a scope's life does not use
        for command in (["systemctl", "--user", "list-units"],
                        ["systemctl", "--user", "is-system-running"],
                        ["systemctl", "--user", "kill", "--signal=SIGCONT", f"{unit}.scope"]):
            r = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
            assert r.returncode == 0 or r.stdout.strip() not in ("", "offline", "unknown"), r.stderr
    finally:
        scope.stop(unit)
        proc.wait(timeout=10)
        conftest.forget_slice(scope.SLICE, seal.real_runtime_dir())
    assert not limit.exists()
    assert _reloads() == before


@pytest.mark.parametrize("ended, active, said", [
    (None, [False, True], None),
    (3, [False], "exited with status 3"),
    (None, [False] * 99, "did not become active")])
def test_start_waits_until_systemd_knows_the_scope(monkeypatch, tmp_path, ended, active, said):
    # stands in for systemd, so the default run covers what start() makes of its answers
    answers = iter(active)
    monkeypatch.setattr(scope, "command", lambda unit, props: ["systemd-run", unit, *props])
    monkeypatch.setattr(scope, "is_active", lambda unit: next(answers))
    monkeypatch.setattr(scope, "_START_TIMEOUT", 0.3)
    child = types.SimpleNamespace(poll=lambda: ended, returncode=ended)
    ran = []
    monkeypatch.setattr(scope.subprocess, "Popen", lambda cmd, **kw: ran.append(cmd) or child)
    if said is None:
        got = scope.start("u", [sys.executable], dict(os.environ), tmp_path / "log", ["P=1"])
        assert got is child
    else:
        with pytest.raises(HarnessError, match=said) as e:
            scope.start("u", [sys.executable], dict(os.environ), tmp_path / "log", ["P=1"])
        assert e.value.code == EXIT_LAUNCH
    assert ran == [["systemd-run", "u", "P=1", sys.executable]]


def _until(true, seconds=15):
    """Wait until `true()`; fail after `seconds`."""
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.05)
