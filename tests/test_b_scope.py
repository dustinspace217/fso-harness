"""scope.stop on a scope that will not die politely (QA SL-4 / CR-1 / SF-4), and scope states.

The first test starts a REAL systemd user scope, like test_scope.py does, but stays in the unit
tier: it never touches the game folder, so it cannot fight other worktrees over the bridge copy.
It is bounded by RuntimeMaxSec=60 and always SIGKILLed in its finally block.
"""
import os
import shutil
import subprocess
import sys
import time

import pytest

from fsoctl import scope
from fsoctl.errors import EXIT_ENGINE, EXIT_LAUNCH, HarnessError

# these test the scope functions themselves (issue #87's tripwire leaves them alone)
pytestmark = pytest.mark.real_scope


def _user_manager_up() -> bool:
    """True if systemd-run exists and a user manager answers (QA TA2-12: a missing user manager
    used to error instead of skip). `is-system-running` prints "offline" when it cannot connect
    and a state word ("running", "degraded", ...) otherwise."""
    if shutil.which("systemd-run") is None:
        return False
    r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True,
                       text=True, timeout=10, check=False)
    return r.stdout.strip() not in ("", "offline")


needs_systemd = pytest.mark.skipif(not _user_manager_up(), reason="needs a systemd user manager")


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


def _systemctl(monkeypatch, group="/user.slice/x.slice", code=0):
    """Stand in for systemctl: `show` gives `group`, `set-property` ends with `code`. Returns the
    commands it was given."""
    asked = []

    def run(cmd, **kw):
        asked.append(cmd)
        show = "show" in cmd
        return subprocess.CompletedProcess(cmd, 0 if show else code, group + "\n" if show else "",
                                           "" if show else "Failed to connect to bus")
    monkeypatch.setattr(scope.subprocess, "run", run)
    return asked


@pytest.mark.parametrize("used, free, limit", [
    (0, 36 * GB, 28 * GB),              # the desktop keeps 8 GB
    (20 * GB, 16 * GB, 28 * GB),        # what runs already is in it: the same 28 GB
    (20 * GB, 5 * GB, 22 * GB)])        # little is free: never under what is held now
def test_the_shared_limit_is_what_is_held_plus_what_is_free_less_the_reserve(monkeypatch, used,
                                                                             free, limit):
    asked = _systemctl(monkeypatch)
    monkeypatch.setattr(scope, "_slice_used_kb", lambda: used)
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: free)
    cmd = scope.command("fso-harness-s1", ["TasksMax=9", "MemoryMax=1K"])
    assert asked == [["systemctl", "--user", "set-property", "--runtime", scope.SLICE,
                      f"MemoryMax={limit}K"]]
    assert cmd == ["systemd-run", "--user", "--scope", "--quiet", "--collect",
                   f"--slice={scope.SLICE}", "--unit", "fso-harness-s1", "-p", "TasksMax=9",
                   "-p", "MemoryMax=1K"]


def test_no_run_starts_without_the_shared_limit(monkeypatch, tmp_path):
    _systemctl(monkeypatch, code=1)
    monkeypatch.setattr(scope, "_slice_used_kb", lambda: 0)
    monkeypatch.setattr(scope.subprocess, "Popen", lambda *a, **kw: pytest.fail("started"))
    with pytest.raises(HarnessError) as e:
        scope.start("u", ["sh"], dict(os.environ), tmp_path / "log", [])
    assert e.value.code == EXIT_LAUNCH
    assert "Failed to connect to bus" in e.value.message


def test_what_the_slice_holds_leaves_out_file_cache(monkeypatch, tmp_path):
    group = tmp_path / "x.slice"
    group.mkdir()
    (group / "memory.current").write_text(f"{900 * 1024}\n")
    (group / "memory.stat").write_text(f"anon 1\ninactive_file {300 * 1024}\n"
                                       f"active_file {100 * 1024}\nshmem 5\n")
    monkeypatch.setattr(scope, "_CGROUPS", tmp_path)
    _systemctl(monkeypatch, "/x.slice")
    assert scope._slice_used_kb() == 500
    _systemctl(monkeypatch, "/gone.slice")          # ended between the two questions
    assert scope._slice_used_kb() == 0
    _systemctl(monkeypatch, "")                     # none runs
    assert scope._slice_used_kb() == 0


@needs_systemd
def test_two_scopes_together_cannot_pass_the_shared_limit(monkeypatch, tmp_path):
    # Real systemd, a slice of the test's own, small numbers: each scope is well inside its own
    # ceiling, the two are not inside the limit they share, and this test outside it lives on.
    name = f"app-fsohtest{os.getpid()}.slice"
    monkeypatch.setattr(scope, "SLICE", name)
    monkeypatch.setattr(scope, "_MEM_FLOOR_KB", 150 * 1024)
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: 0)
    hold = ("import time; time.sleep(1); b = b'x' * (100 << 20); "
            "print('holds', flush=True); time.sleep(20)")
    units = [f"fso-harness-btest{os.getpid()}{c}" for c in "ab"]
    procs = []
    try:
        for unit in units:
            log = tmp_path / unit
            procs.append(scope.start(unit, [sys.executable, "-c", hold], dict(os.environ), log,
                                     ["MemoryMax=400M", "MemorySwapMax=0", "RuntimeMaxSec=60"]))
            if unit == units[0]:
                _until(lambda log=log: "holds" in log.read_text())
                assert 100 * 1024 <= scope._slice_used_kb() < 150 * 1024
                # the second start would raise the limit by what the first holds
                monkeypatch.setattr(scope, "_slice_used_kb", lambda: 0)
        _until(lambda: any(p.poll() is not None for p in procs))
        assert -9 in [p.poll() for p in procs]
        shown = subprocess.run(["systemctl", "--user", "show", name, "-p", "ControlGroup"],
                               capture_output=True, text=True, timeout=10, check=False).stdout
        assert shown.strip().endswith(f"/app.slice/{name}")
    finally:
        for unit in units:
            subprocess.run(["systemctl", "--user", "kill", "--signal=SIGKILL", f"{unit}.scope"],
                           capture_output=True, timeout=10, check=False)
        for p in procs:
            p.wait(timeout=10)
        for verb in ("stop", "revert"):
            subprocess.run(["systemctl", "--user", verb, name], capture_output=True, timeout=10,
                           check=False)


def _until(true, seconds=15):
    """Wait until `true()`; fail after `seconds`."""
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.05)
