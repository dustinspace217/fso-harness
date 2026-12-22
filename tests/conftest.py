"""Shared pytest fixtures.

tmp_runtime: every unit test that touches sessions gets its own private runtime root and state
folder, so tests never see each other's sessions or the user's real ones, and never write the
real audit log.
no_update_check (autouse): fsoctl's update check is off (the switch, inherited by child
processes) and urlopen is replaced by a stand-in that fails the test at teardown if it is reached.
fresh_scope_cache (autouse): launcher's per-process scope cache starts empty in every test.
no_real_scope (autouse): the real scope, job and process-group calls of both modules of each
pair (fsoctl.scope / win_scope: start, run, command, is_active, active_units, state, stop, _kill
where present; linux_procs / win_procs: in_group, ask_stop) fail the test if reached (issue #87); a
test that means to call them, or tests a twin module's own function against fakes, carries the
mark "real_scope". Real tiers keep them.
the seal (tests/seal.py, first thing here): this process and its children have no address for the
user's systemd, D-Bus, login manager, windows or sound, except during a test that carries a mark in
seal.LIVE_TIERS. It holds outside tests too (fixtures, collection, child processes), where the
monkeypatched guards below do not.
own_slice (autouse): a scope a unit test really starts goes into a slice of this test process,
never the one the user's sessions share (issue #98).
no_real_runtime (autouse): the harness's own folders are under tmp_path except in the real tiers.
no_listed_mod_folders (autouse): FSO_HARNESS_MOD_FOLDERS is unset except in the engine tier.
no_real_pulse (autouse): sound._pactl raises PactlMissing and sound.check_device_names passes
unless a test replaces them, and the sound lock lives in the test's temp folder, so no test
loads, unloads or lists anything on the user's real sound server. Engine-tier tests included:
only a test marked "sound" talks to the real server (test_sound_live.py).
no_host_ports (autouse): launcher.port_free answers "free" without binding anything (and launch does
not wait for a game port no engine can own), so the unit
tier never opens a socket on the host and parallel workers cannot race for one; tests of the
test bind itself mark themselves "host_ports". Real-engine tiers keep the real test bind.
no_pointer_prime (autouse): launch's first mouse move (xinput.prime_pointer, issue #62) is a no-op
in the unit tier, where no display or engine window exists; tests/test_prime_pointer.py tests
it directly. Real-engine tiers keep it.
hermetic_display (autouse): the display choice's host probes answer "no weston, no GPU, no
nvidia-smi, no glxinfo" without looking at the machine (QA TA-3: launch tests ran the real
which/glob/nvidia-smi, runner tests ran the real glxinfo against fake displays, so results and
timing depended on the host). Tests that want Weston stub the probes themselves; tests of the
probes call the real functions captured at import (tests/test_display.py). Real tiers keep them.
engine_env: engine-tier tests run only when the real game folder and engine binary are configured.

Which tests run on which OS (cross-platform Plan B): the unit tier grew up on Linux, and part
of it tests Linux facilities (systemd scopes, fcntl locks, the sandbox, PipeWire) or features
other systems do not have yet (the editors, matches). LINUX_ONLY_FILES lists the files that
are wholly so, each with its reason; they are not collected anywhere else. Single tests in
mixed files carry the marker `linux`. Tests that create symbolic links carry `symlinks` and
are skipped where the account may not create them (Windows without Developer Mode).
"""
import contextlib
import functools
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

import pytest

from tests import seal

seal.close()    # before fsoctl is imported: see seal.py

# ruff: noqa: E402 - the order above is the point
from fsoctl import display, launcher, platform, scope, sound, xinput
from fsoctl.errors import EXIT_LAUNCH


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    """Lift the seal around one test that needs the real desktop, its set-up and clean-up
    included, and put it back after: whatever else was selected with it stays sealed. (A fixture
    shared by several tests may be cleaned up during another test's turn; only forget_test_slice
    is, and it lifts the seal itself.)"""
    if not seal.is_live(item):
        return (yield)
    seal.unseal(os.environ)
    # Not in a `finally`: only Ctrl+C or pytest.exit raises here. No test runs after that, but the
    # interrupted one's fixtures are cleaned up later, and they still have to reach what they made.
    result = yield
    if sys.platform == "linux":
        seal.seal(os.environ)
    return result


# Test file -> what it tests that only Linux has (so far). Not collected on other systems:
# several cannot even be imported there (fcntl, resource, os.O_DIRECTORY).
LINUX_ONLY_FILES = {
    "test_display.py": "the Linux display choice and the runner's Weston start (Weston, Xwayland)",
    "test_sound_live.py": "the user's real PulseAudio/PipeWire server (opt-in tier: -m sound)",
    "test_weston_plumbing.py": "the Linux display choice through launcher and runner (signals)",
    "test_b_bridge_install.py": "holds the bridge lock with fcntl, standing in for another process",
    "test_b_crash.py": "the Linux crash report (coredumpctl and gdb)",
    "test_b_launcher.py": "holds the launch lock with fcntl; the systemd launch path",
    "test_b_runner.py": "the Linux runner (Xvfb, signals, process groups)",
    "test_crash_unit.py": "the Linux crash report; Windows has tests/test_platform_crash.py",
    "test_d_build.py": "holds the build lock with fcntl; the systemd-run build command",
    "test_d_docs.py": "holds the api_docs lock with fcntl",
    "test_d_fred.py": "the editor verbs (Windows: Plan C)",
    "test_fred_check_unit.py": "the editor verbs (Windows: Plan C)",
    "test_match_real.py": "matches (Windows: Plan E)",
    "test_match_unit.py": "matches (Windows: Plan E)",
    "test_platform_select.py": "reloads the platform package as another OS around the Linux "
                               "modules, which import only on Linux",
    "test_safefs.py": "the Linux safefs (O_NOFOLLOW walks); Windows has "
                      "tests/test_platform_safefs.py",
    "test_sandbox.py": "the bwrap sandbox",
    "test_sandbox_mutation3e.py": "the bwrap sandbox",
    "test_sandbox_plants.py": "the bwrap sandbox",
    "test_sandbox_round3.py": "the bwrap sandbox",
    "test_sandbox_round3b.py": "the bwrap sandbox",
    "test_sandbox_round3c.py": "the bwrap sandbox",
    "test_sound.py": "per-session sound through PipeWire (Windows: Plan E)",
    "test_web_panel.py": "the standalone server's web panel (multiplayer; Windows: Plan E)",
}


def pytest_ignore_collect(collection_path, config):
    """Leave the Linux-only test files uncollected on every other system (see above)."""
    if sys.platform != "linux" and collection_path.name in LINUX_ONLY_FILES:
        return True
    return None


def pytest_report_header(config):
    """Say in the run's header how much was left out, so a short Windows run is not mistaken
    for the whole tier."""
    if sys.platform == "linux":
        return None
    return (f"fso-harness: {len(LINUX_ONLY_FILES)} test files test Linux facilities and are "
            "not collected on this OS (tests/conftest.py, LINUX_ONLY_FILES)")


@functools.cache
def _symlinks_allowed() -> bool:
    """True when this account may create a symbolic link (asked once, in a temp folder)."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.symlink(os.path.join(folder, "target"), os.path.join(folder, "link"))
        except OSError:
            return False
    return True


def pytest_collection_modifyitems(config, items):
    """Skip `linux` tests off Linux, `symlinks` tests where links cannot be made, and `memcap`
    tests unless the run asked for them by name (-m memcap, alone or in an expression)."""
    memcap_asked = "memcap" in (config.getoption("-m") or "")
    for item in items:
        if item.get_closest_marker("memcap") and not memcap_asked:
            # WHY not part of `-m engine`: the test has the kernel OOM-kill a process on
            # purpose, and the desktop reports every such kill as a memory shortage. Nine of
            # those in one day of engine runs read as the machine running out of memory.
            item.add_marker(pytest.mark.skip(reason="has the kernel OOM-kill a process on "
                                                    "purpose; run it with -m memcap"))
        if item.get_closest_marker("linux") and sys.platform != "linux":
            item.add_marker(pytest.mark.skip(reason="tests Linux behaviour (a Linux tool, "
                                                    "path or feature not on this OS yet)"))
        if item.get_closest_marker("symlinks") and not _symlinks_allowed():
            item.add_marker(pytest.mark.skip(reason="this account may not create symbolic "
                                                    "links (Windows: turn on Developer Mode)"))


@pytest.fixture(autouse=True)
def no_real_runtime(monkeypatch, request, tmp_path):
    """Keep every unit test out of the user's real runtime root, state folder and sandbox prefs,
    whether or not it asks for tmp_runtime. Born 2026-12-14: a test that made a session record
    without it left 194 records among the user's own. Not the real tiers, whose own fixtures choose
    the folders."""
    if any(request.node.get_closest_marker(m) for m in ("engine", "qtfred", "vulkan", "sound")):
        return
    for var in ("RUNTIME", "STATE", "SANDBOX_ROOT"):
        monkeypatch.setenv(f"FSO_HARNESS_{var}", str(tmp_path / f"unasked-{var.lower()}"))
    # and out of the user's real cache: a launch looks there for the build's API reference
    # (docs.reference_hooks), so a unit test would behave by what the developer has cached
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "unasked-cache"))


@pytest.fixture
def tmp_runtime(tmp_path, monkeypatch):
    """Point the harness runtime root at a private temp dir for one test; return that dir.

    Also points the persistent state folder (the audit log) at tmp_path/"state", so no unit test
    appends to the user's real ~/.local/state/fso-harness/audit.log, and the sandbox sessions'
    on-disk prefs root at tmp_path/"sandbox-runs".
    """
    root = tmp_path / "rt"
    monkeypatch.setenv("FSO_HARNESS_RUNTIME", str(root))
    monkeypatch.setenv("FSO_HARNESS_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("FSO_HARNESS_SANDBOX_ROOT", str(tmp_path / "sandbox-runs"))
    # The tests' sandbox root is on /tmp, which has less free space than the 10 GiB floor.
    monkeypatch.setenv("FSO_HARNESS_SANDBOX_FREE_MIN", str(1 << 20))
    return root


@pytest.fixture(autouse=True)
def no_update_check(monkeypatch):
    """Keep every test off the network, in two layers. fsoctl's update check (fsoctl/update.py)
    asks GitHub from `fsoctl version` and `fsoctl launch`: the off switch stops it here and in
    every child process (they inherit it); and urlopen itself is replaced, so a test that removes
    the switch and forgets to replace the request fails at teardown instead of quietly reaching
    GitHub (the check swallows every error, so only the record can tell). Tests of the check
    itself remove the variable and replace the request or urlopen."""
    monkeypatch.setenv("FSO_HARNESS_NO_UPDATE_CHECK", "1")
    reached = []

    def no_network(*args, **kwargs):
        reached.append(args)
        raise OSError("the test suite does not reach the network")
    monkeypatch.setattr("urllib.request.urlopen", no_network)
    yield
    assert not reached, f"a test let fsoctl reach urlopen: {reached}"


# The scope and process-group functions that ask the OS themselves (issue #87): systemctl and
# signals on Linux, the job-object API on Windows. They are replaced on BOTH modules of each pair
# on every system (both import everywhere: the parity test needs them), so a test that calls a
# Windows module's own function unmarked fails on Linux too (G87-1). Composites (is_gone) trip
# through them. What this does NOT see, e.g. (F87-3/F87-10, G87-6): a branch the product runs
# on one system only (launcher's GROUPS_PER_LOGIN / GROUP_TIME_LIMIT paths ask is_gone and stop
# on Windows alone; build.py starts scope.run behind platform.NAME), and with it the #82 shape:
# Linux's is_gone reads state() and Windows' reads is_active(), so a test that stubs only one
# fails only on the other system (test_win_session.py's `windows` fixture is the Linux-side
# check for those paths); a test that swaps launcher.scope or launcher.procs for a module other
# than the twins; calls made at import, at collection or in a module- or session-scoped fixture
# (outside a test's monkeypatch; none exists today);
# calls made in child processes; and the read-only
# lookups (pid_alive, pid_start, pid_ended, gone, socket_owner_pids, loaded_libraries).
_REAL_SCOPE_CALLS = ("start", "run", "command", "is_active", "active_units", "state", "stop",
                     "_kill")
_REAL_PROCS_CALLS = ("in_group", "ask_stop")
_REAL_TIERS = (*seal.LIVE_TIERS, "winlive", "real_scope")


def _tripwired_modules() -> tuple:
    """(module, names) for every module of each pair, this system's and the other's."""
    from fsoctl.platform import linux_procs, win_procs, win_scope  # noqa: PLC0415
    return ((scope, _REAL_SCOPE_CALLS), (win_scope, _REAL_SCOPE_CALLS),
            (linux_procs, _REAL_PROCS_CALLS), (win_procs, _REAL_PROCS_CALLS))


class RealScopeCall(BaseException):
    """Raised by the tripwire: a BaseException, so the product's `except Exception` cannot
    swallow it and leave the test passing on a wrong path."""


def install_tripwires(monkeypatch) -> list[str]:
    """Replace the real scope / process-group calls (both modules of each pair) with tripwires
    that record the call and raise RealScopeCall; return the record. Each keeps the original's
    name and signature (functools.wraps; the parity test reads them)."""
    reached: list[str] = []
    for module, names in _tripwired_modules():
        for name in (n for n in names if hasattr(module, n)):
            @functools.wraps(getattr(module, name))
            def tripwire(*args, _name=name, **kwargs):
                reached.append(_name)
                raise RealScopeCall(f"a unit test reached the real {_name}: stub it, or mark "
                                    "the test real_scope")
            monkeypatch.setattr(module, name, tripwire)
    return reached


def assert_not_reached(reached: list[str]) -> None:
    """Fail the test if any tripwire fired, also where the product caught the raise."""
    assert not reached, f"a unit test reached real scope calls: {sorted(set(reached))}"


def guard(monkeypatch, real: bool):
    """The body of no_real_scope as a plain generator, so a test can drive it (G87-3): install
    the tripwires (unless `real`), yield, then fail if any fired."""
    if real:
        yield
        return
    reached = install_tripwires(monkeypatch)
    yield
    assert_not_reached(reached)


@pytest.fixture(autouse=True)
def no_real_scope(monkeypatch, request):
    """Keep every unit test off the real scope, job and process-group calls (issue #87; two
    Windows-only CI failures fixed in #82 came from tests that reached them). A test that needs
    an answer stubs the function (its own monkeypatch comes later and wins); the teardown fails
    any test that reached the real thing. Tests that mean to reach them carry the `real_scope`
    mark; the real tiers are left alone. WHY the test's own monkeypatch and not a private one
    (review F87-7 weighed): one undo stack restores in the reverse order of the setattrs; with
    two, a test stub's undo could put back the tripwire after this fixture had restored the
    real function, and the tripwire would leak into later tests. The cost: a test that calls
    monkeypatch.undo() mid-test drops the tripwires, and every other autouse stub, for the rest
    of that test (none does today; as_windows in test_platform_select.py undoes in its own
    teardown, after the test body, which is harmless)."""
    yield from guard(monkeypatch, any(request.node.get_closest_marker(m) for m in _REAL_TIERS))


@pytest.fixture(autouse=True)
def fresh_scope_cache():
    """Clear launcher's in-process scope cache before every test (QA TA2-10), so one test's
    cached "scope active" answer can never reach another test."""
    launcher._scope_seen.clear()


@pytest.fixture(autouse=True)
def no_listed_mod_folders(monkeypatch, request):
    """Start every test with no listed mod folders (sandbox.mod_folders), as a new user has. Not
    the engine tier: FSO_TEST_MODS may name a mod the developer links in from a listed folder."""
    if request.node.get_closest_marker("engine"):
        return
    monkeypatch.delenv("FSO_HARNESS_MOD_FOLDERS", raising=False)


@pytest.fixture(autouse=True)
def no_real_pulse(monkeypatch, request, tmp_path):
    """Keep every test off the user's sound server unless it is marked "sound" (see above)."""
    if request.node.get_closest_marker("sound"):
        return

    def refuse(*args):
        raise sound.PactlMissing(EXIT_LAUNCH, "pactl is not installed (test stub)", "")
    monkeypatch.setattr(sound, "_pactl", refuse)
    monkeypatch.setattr(sound, "check_device_names", lambda binary, sid, lib_dir, cwd: None)
    monkeypatch.setattr(sound, "_runtime_dir", lambda: str(tmp_path))


@pytest.fixture(autouse=True)
def roomy_machine(monkeypatch, request):
    """Give the unit tier a fixed machine with room to spare (64 GB available),
    so launch tests do not depend on the memory of the box they run on: the launch refusal
    (scope.room_for_engine) reads /proc/meminfo, and a 16 GB CI runner with 6 GB free refused
    every launch test while this workstation passed them. Tests of the refusal itself set this
    reader again with their own numbers, which wins over this default. Real-engine tiers
    (engine, qtfred, vulkan, sound) keep the real reader: they start real processes."""
    if any(request.node.get_closest_marker(m) for m in ("engine", "qtfred", "vulkan", "sound")):
        return
    monkeypatch.setattr(scope, "_mem_available_kb", lambda: 64 * 1048576)
    # The same for the scope module this OS really uses (the Job Object twin on Windows).
    monkeypatch.setattr(platform.scope, "_mem_available_kb", lambda: 64 * 1048576)


TEST_SLICE = f"app-fsohtest{os.getpid()}.slice"
_SLICE_USED = pytest.StashKey[bool]()    # set once a test may have started scopes in TEST_SLICE


def forget_slice(name: str, runtime: str) -> None:
    """Stop the test slice `name` and delete the limit set-property left for it under `runtime`.
    Any other name is refused: `stop` on the desktop's own slice would end the desktop.
    NEVER `systemctl revert` here, nor any verb that makes systemd reload: see seal.py. The
    stopped slice is gone from systemd's memory, so deleting its files needs no reload."""
    if not re.fullmatch(r"app-fsohtest\d+\.slice", name):
        raise ValueError(f"not a test's own slice: {name}")
    try:
        r = subprocess.run(["systemctl", "--user", "stop", name], capture_output=True, text=True,
                           timeout=10, check=False)
        problem = r.stderr.strip() if r.returncode not in (0, 5) else ""    # 5: not loaded
    except (OSError, subprocess.TimeoutExpired) as e:
        problem = repr(e)
    shutil.rmtree(Path(runtime) / "systemd" / "user.control" / f"{name}.d", ignore_errors=True)
    if problem:         # last: with warnings as errors this raises
        warnings.warn(f"could not stop {name}, which may still hold test programs: {problem}",
                      stacklevel=2)


@pytest.fixture(scope="session", autouse=True)
def forget_test_slice(request):
    """After a run whose tests could really start scopes in the test slice, forget it. Not after
    each test: a test's own stand-in for subprocess.run is still in place then."""
    yield
    if request.config.stash.get(_SLICE_USED, False):
        with seal.lifted():
            forget_slice(TEST_SLICE, seal.real_runtime_dir())


@pytest.fixture(autouse=True)
def own_slice(monkeypatch, request, tmp_path):
    """Keep unit tests off the slice the user's sessions share. WHY: starting a scope sets that
    slice's memory limit, from the 64 GB roomy_machine makes up, so one plain pytest run took the
    limit away from every live session (QA 2026-12-21)."""
    if not any(request.node.get_closest_marker(m) for m in ("engine", "qtfred", "vulkan",
                                                            "sound")):
        monkeypatch.setattr(scope, "SLICE", TEST_SLICE)
        monkeypatch.setattr(scope, "_lock_dir", lambda: tmp_path)
        if request.node.get_closest_marker("live_systemd"):
            request.config.stash[_SLICE_USED] = True


def exit_code(proc: subprocess.Popen, timeout: float) -> int:
    """Wait for `proc` to end and return its exit code as Popen gives it, WITHOUT reaping it: until
    end_group reaps it, its number cannot go to another process. (Signal it with os.kill, not
    proc.send_signal, which reaps a process that has ended.)"""
    if proc.returncode is not None:
        return proc.returncode
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if info:
            return info.si_status if info.si_code == os.CLD_EXITED else -info.si_status
        time.sleep(0.05)
    raise subprocess.TimeoutExpired(proc.args, timeout)


def end_group(proc: subprocess.Popen) -> None:
    """Kill what is left of the process group `proc` leads (start_new_session), then reap it. Only
    while proc is not reaped: after that the number may be another program's group."""
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)


@pytest.fixture(autouse=True)
def no_host_ports(monkeypatch, request):
    """See the module docstring: port_free is a stub unless the test opts in or is a real tier."""
    if any(request.node.get_closest_marker(m)
           for m in ("engine", "qtfred", "vulkan", "sound", "host_ports")):
        return
    monkeypatch.setattr(launcher, "port_free", lambda proto, port: True)
    # Launch tests run no engine, so nothing can own the game port: do not wait for it.
    monkeypatch.setattr(launcher, "_GAME_PORT_WAIT", 0.0)


@pytest.fixture(autouse=True)
def no_pointer_prime(monkeypatch, request):
    """See the module docstring: the first mouse move is a stub unless this is a real tier or the
    test asks for the real one (marker "pointer_prime")."""
    if any(request.node.get_closest_marker(m)
           for m in ("engine", "qtfred", "vulkan", "sound", "pointer_prime")):
        return
    monkeypatch.setattr(xinput, "prime_pointer", lambda sess: None)


@pytest.fixture(autouse=True)
def hermetic_display(monkeypatch, request):
    """See the module docstring: the display probes are stubs unless this is a real tier."""
    if any(request.node.get_closest_marker(m) for m in ("engine", "qtfred", "vulkan", "sound")):
        return
    monkeypatch.setattr(display, "_has_program", lambda name: False)
    monkeypatch.setattr(display, "_has_render_node", lambda: False)
    monkeypatch.setattr(display, "_free_video_memory_mib", lambda: None)
    monkeypatch.setattr(display, "gl_renderer", lambda x_display, engine_env: None)


@pytest.fixture
def engine_env():
    """Return (fs2path, fso_bin) or skip when the real engine isn't configured."""
    fs2 = os.environ.get("FS2PATH")
    fso = os.environ.get("FSO_BIN")
    if not fs2 or not fso or not Path(fso).exists() or not Path(fs2).is_dir():
        pytest.skip("FS2PATH and FSO_BIN must point at a game dir and an engine binary")
    return Path(fs2), Path(fso)
