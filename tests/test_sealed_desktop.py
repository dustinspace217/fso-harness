"""No test run may disturb the desktop of the person running it (tests/seal.py).

On 2026-12-21 this suite's own cleanup made the user's systemd reload 64 times in a minute under
mutmut; systemd then stopped KWin and Plasma, which logged the user out. These tests hold the layers
that now stand in the way, each where it is USED: a helper that works but is no longer called, or a
test that skips when its protection is gone, is how the next one would get through (QA 2026-12-22).
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
import warnings
from pathlib import Path

import pytest

from fsoctl import envsetup
from tests import conftest, seal

ROOT = Path(__file__).resolve().parent.parent
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux's")

# The systemctl verbs in use: none makes systemd reload (test_b_scope.py asks the real one). `stop`
# and `kill` could still be aimed at the desktop: scope.py gives them only its own unit names, and
# conftest.forget_slice refuses any name but a test's.
SAFE_VERBS = {"show", "set-property", "is-active", "list-units", "kill", "stop",
              "is-system-running"}
# In any text, and in the words of a list: a verb that reloads or ends systemd's work, a login
# ended, or systemd asked over D-Bus directly. NOT seen, e.g.: a command put together at run time.
RELOADS = re.compile(
    r"systemctl\b[^\n]*\s(daemon-re(load|exec)|revert|(re)?enable|disable|edit|(un)?mask|link|"
    r"preset(-all)?|(try-)?restart|add-(wants|requires)|set-default|isolate|exit)\b"
    r"|org\.freedesktop\.systemd1|loginctl\s+(terminate|kill)")


def _starts_with_systemctl(text) -> bool:
    return isinstance(text, str) and text.rsplit("/", 1)[-1] == "systemctl"


def _systemctl_verbs(source: str) -> list:
    """The verb of every list or tuple in Python `source` that has "systemctl" in it; None for a
    verb that is not written out there, which is how the harmful one got past a reader. A bare
    ["systemctl"] is no command where it only names one in an exception."""
    tree, verbs = ast.parse(source), []
    named = {id(a) for n in ast.walk(tree) if isinstance(n, ast.Call)
             and ast.unparse(n.func).endswith("TimeoutExpired") for a in n.args}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)) or id(node) in named:
            continue
        words = [getattr(e, "value", None) for e in node.elts]
        at = next((i for i, w in enumerate(words) if _starts_with_systemctl(w)), None)
        if at is not None:
            rest = [w for w in words[at + 1:] if w is None or not str(w).startswith("-")]
            verbs.append(rest[0] if rest else None)
    return verbs


def _strings(source: str) -> list[str]:
    """Every string in Python `source` that is not a docstring, and the words of every list or tuple
    as one string."""
    tree = ast.parse(source)
    prose = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    commands = [" ".join(str(getattr(e, "value", "?")) for e in n.elts) for n in ast.walk(tree)
                if isinstance(n, (ast.List, ast.Tuple))]
    return commands + [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)
                       and isinstance(n.value, str) and id(n) not in prose]


def _files(pattern: str) -> list[Path]:
    """The repository's own files of that kind; not the MCP server's venv, not mutmut's copies,
    and not this file, whose strings are examples of what must not be there."""
    return [p for folder in ("fsoctl", "tests", "mcp", "probes", "examples")
            for p in (ROOT / folder).rglob(pattern)
            if ".venv" not in p.parts and p.name != Path(__file__).name]


def test_no_command_in_the_repository_can_make_systemd_reload():
    seen, texts = set(), {}
    for path in _files("*.py"):
        source = path.read_text(encoding="utf-8")
        verbs = _systemctl_verbs(source)
        assert set(verbs) <= SAFE_VERBS, (path, verbs)
        seen |= set(verbs)
        texts[path] = _strings(source)
    assert seen == SAFE_VERBS       # so it did read the real commands, and no verb is allowed idly
    for path in _files("*.sh"):
        texts[path] = [line for line in path.read_text(encoding="utf-8").splitlines()
                       if not line.lstrip().startswith("#")]
    assert any(p.suffix == ".sh" for p in texts)
    assert [(p, t) for p, lines in texts.items() for t in lines if RELOADS.search(t)] == []


@pytest.mark.parametrize("source, verbs", [
    ('run(["systemctl", "--user", "revert", x])', ["revert"]),
    ('run(("systemctl", "--user", "revert", x))', ["revert"]),
    ('run(["/usr/bin/systemctl", "daemon-reload"])', ["daemon-reload"]),
    ('run(["timeout", "5", "systemctl", "--user", "revert"])', ["revert"]),
    ('for verb in ("stop", "revert"): run(["systemctl", "--user", verb, x])', [None]),
    ('S = ["systemctl", "--user"]; run([*S, "revert", x])', [None]),
    ('run(["systemctl"] + rest)', [None]),
    ('run(["systemctl", "--user", "stop", x])', ["stop"]),
    ('raise TimeoutExpired(["systemctl"], 5)', []),
    ('run([shutil.which("systemctl"), "revert"])', [])])    # NOT seen: a looked-up program
def test_the_scan_sees_the_verb(source, verbs):
    assert _systemctl_verbs(source) == verbs


@pytest.mark.parametrize("text, found", [
    ("systemctl --user revert x", True), ("/bin/systemctl daemon-reload", True),
    ("sh -c 'systemctl --user enable x'", True), ("loginctl terminate-session 5", True),
    ("busctl --user call org.freedesktop.systemd1 / M Reload", True),
    ("is systemd --user running? `systemctl --user status`", False),
    ("systemctl --user stop x.scope", False)])
def test_the_text_scan_knows_a_reload(text, found):
    assert bool(RELOADS.search(text)) is found


def test_the_text_scan_reads_a_command_written_as_a_list():
    assert any(RELOADS.search(t) for t in _strings('run(["loginctl", "terminate-session", x])'))


# ---- the seal, as this very process has it ---------------------------------------------------

@linux_only
def test_an_ordinary_test_has_no_address_for_the_desktop(request):
    # No skip here, whatever else was selected: the seal is lifted for live tests alone. The names
    # are written out, not read from seal.py, so that one dropped there fails here.
    here = "/nonexistent/fso-harness-tests"
    assert not Path(here).exists()
    assert os.environ["XDG_RUNTIME_DIR"] == here
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={here}/bus"
    assert os.environ["DBUS_SYSTEM_BUS_ADDRESS"] == f"unix:path={here}/system-bus"
    for var in ("WAYLAND_DISPLAY", "XAUTHORITY", "SESSION_MANAGER", "PULSE_SERVER",
                "PIPEWIRE_REMOTE"):
        assert var not in os.environ
    if not request.config.pluginmanager.hasplugin("xvfb"):      # it sets a display of its own
        assert "DISPLAY" not in os.environ
    addresses = {v for v in envsetup.DESKTOP_SESSION_VARS if not v.startswith(("XDG_", "KDE_"))}
    assert addresses - {"DESKTOP_SESSION"} <= set(seal.SEALED)    # the product's list has no other


@linux_only
@pytest.mark.skipif(shutil.which("systemctl") is None, reason="needs systemctl")
def test_a_child_process_of_an_ordinary_test_cannot_reach_systemd():
    # `show` only reads, so this is harmless where the seal is broken
    r = subprocess.run(["systemctl", "--user", "show", "-p", "Version"], capture_output=True,
                       text=True, timeout=10, check=False)
    assert r.returncode != 0 and "Version=" not in r.stdout


@pytest.mark.live_systemd
@pytest.mark.real_scope
def test_a_live_test_does_reach_systemd():
    # the other half: the same question answered, so the test above cannot pass for want of systemd
    r = subprocess.run(["systemctl", "--user", "show", "-p", "Version"], capture_output=True,
                       text=True, timeout=10, check=False)
    assert "Version=" in r.stdout, r.stderr


def _pytest(tmp_path, body: str, *args, **env) -> subprocess.CompletedProcess:
    """Run a real pytest on a file of `body` beside a conftest that is ours, and return it."""
    (tmp_path / "conftest.py").write_text("from tests.conftest import *  # noqa: F403\n"
                                          "from tests.conftest import pytest_runtest_protocol\n")
    (tmp_path / "test_x.py").write_text(textwrap.dedent(body))
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "-p", "no:xvfb", "--rootdir", str(tmp_path), "-c", os.devnull,
                           str(tmp_path), *args],
                          capture_output=True, text=True, timeout=60, check=False, cwd=tmp_path,
                          env={**os.environ, "PYTHONPATH": str(ROOT), **env})


@linux_only
@pytest.mark.skipif(seal.in_jail(), reason="mutmut's fsoctl imports only from mutants/")
def test_the_seal_is_lifted_for_a_live_test_alone_and_closes_after_it(tmp_path):
    r = _pytest(tmp_path, '''
        import os, pytest
        def where(): return os.environ["XDG_RUNTIME_DIR"], os.environ.get("DISPLAY")
        sealed = ("/nonexistent/fso-harness-tests", None)
        at_import = where()
        def test_before(): assert at_import == where() == sealed
        @pytest.mark.sound
        def test_live(): assert where() == ("/run/real", ":7")
        def test_after(): assert where() == sealed
        @pytest.mark.engine
        def test_live_that_fails():
            assert where() == ("/run/real", ":7")
            pytest.fail("on purpose")
        def test_last(): assert where() == sealed
        ''', XDG_RUNTIME_DIR="/run/real", DISPLAY=":7")
    assert "1 failed, 4 passed" in r.stdout, r.stdout + r.stderr
    assert "on purpose" in r.stdout


@linux_only
@pytest.mark.skipif(seal.in_jail(), reason="mutmut's fsoctl imports only from mutants/")
def test_an_interrupted_live_test_still_cleans_up_what_it_made(tmp_path):
    # pytest cleans up after Ctrl+C outside the test's turn
    r = _pytest(tmp_path, '''
        import os, pytest
        @pytest.fixture
        def made():
            yield
            print("cleaned at", os.environ["XDG_RUNTIME_DIR"])
        @pytest.mark.sound
        def test_live(made): raise KeyboardInterrupt
        ''', "-s", XDG_RUNTIME_DIR="/run/real")
    assert "cleaned at /run/real" in r.stdout, r.stdout + r.stderr


def test_seal_and_unseal_give_back_what_was_there():
    before = {"XDG_RUNTIME_DIR": "/run/user/7", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/b",
              "DISPLAY": ":0", "A": "1"}
    env = dict(before)
    seal.seal(env)
    assert "DISPLAY" not in env
    seal.seal(env)                           # an xdist worker seals what is sealed already
    seal.unseal(env)
    assert env == before                     # and what was not set is not set


def test_a_display_given_to_the_tests_is_not_replaced_by_the_users():
    env = {"DISPLAY": ":0"}
    seal.seal(env)
    env["DISPLAY"] = ":4"                    # pytest-xvfb
    for _ in range(2):                       # two live tests
        seal.unseal(env)
        assert env["DISPLAY"] == ":4"
        seal.seal(env)


# ---- mutation runs ---------------------------------------------------------------------------

@pytest.mark.parametrize("here, environ, jailed, refused", [
    ("/r/mutants/tests/seal.py", {}, False, True),
    ("/r/tests/seal.py", {"MUTANT_UNDER_TEST": ""}, False, True),
    ("/r/mutants/tests/seal.py", {"MUTANT_UNDER_TEST": "x"}, True, False),
    ("/r/tests/seal.py", {}, False, False)])
def test_mutants_run_only_in_the_jail(here, environ, jailed, refused):
    refusal = seal.mutation_refusal(Path(here), environ, jailed)
    assert ("tests/mutate.sh" in (refusal or "")) is refused


@pytest.mark.parametrize("run, first, jailed", [
    (["fso-harness-mutation-jail"], "bwrap", True),
    (["fso-harness-mutation-jail"], "systemd", False),
    (["fso-harness-mutation-jail"], "sh", False),
    (["fso-harness-mutation-jail"], None, False),           # /proc/1 not readable
    (["fso-harness-mutation-jail", "user"], "bwrap", False),
    (["user", "systemd"], "conmon", False),                 # some other container
    ([], "bwrap", False)])
def test_only_proof_of_the_jail_counts(tmp_path, run, first, jailed):
    (tmp_path / "run").mkdir()
    for name in run:
        (tmp_path / "run" / name).mkdir()
    if first:
        (tmp_path / "comm").write_text(first + "\n")
    assert seal.in_jail(tmp_path / "run", tmp_path / "comm") is jailed


@linux_only
@pytest.mark.skipif(seal.in_jail(), reason="this run is in the jail")
def test_a_mutation_run_stops_before_the_broken_code_is_even_imported(tmp_path):
    (tmp_path / "fsoctl").mkdir()
    (tmp_path / "fsoctl" / "__init__.py").write_text("print('IMPORTED', flush=True)\n")
    r = _pytest(tmp_path, "def test_x(): print('RAN')\n", "-s", MUTANT_UNDER_TEST="x",
                PYTHONPATH=f"{tmp_path}{os.pathsep}{ROOT}")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "tests/mutate.sh" in r.stderr
    assert "IMPORTED" not in r.stdout and "RAN" not in r.stdout
    # and the reason is seen under mutmut, which runs pytest in its own process with its output
    # caught, and shows what it caught only when pytest returns
    as_mutmut = ("import io, sys, pytest; real = sys.stderr; sys.stderr = io.StringIO()\n"
                 "try: pytest.main(['-p', 'no:xvfb', '-c', '/dev/null', 'test_x.py'])\n"
                 "finally: sys.stderr = real")
    r = subprocess.run([sys.executable, "-c", as_mutmut], capture_output=True, text=True,
                       timeout=60, check=False, cwd=tmp_path,
                       env={**os.environ, "PYTHONPATH": str(ROOT), "MUTANT_UNDER_TEST": "x"})
    assert "tests/mutate.sh" in r.stderr, r.stdout + r.stderr


_REPORT = '''#!/usr/bin/python3
import json, os, socket
def can_write(folder):    # False on a read-only mount too (EROFS)
    return os.access(folder, os.W_OK)
home = os.path.expanduser("~")
open(home + "/.cache/written-by-a-mutant", "w").close()
report = {
    "run": os.listdir("/run"), "first": open("/proc/1/comm").read().strip(),
    "pids": len([p for p in os.listdir("/proc") if p.isdigit()]),
    "links": [n for _, n in socket.if_nameindex()], "x11": os.listdir("/tmp/.X11-unix"),
    "display": os.environ.get("DISPLAY"), "disk": can_write(os.environ["REAL"]),
    "root": can_write("."), "tmp": os.listdir("/tmp"), "caches": os.listdir(home + "/.cache")}
json.dump(report, open("mutants/report.json", "w"))
'''


def _mutate(tmp_path, **env) -> tuple[subprocess.CompletedProcess, Path]:
    """Run the real mutate.sh of a made-up repository, with a mutmut that reports what it can do."""
    repo, home = tmp_path / "repo", tmp_path / "home"
    for folder in (repo / "tests", repo / "bin", home / ".cache" / "real"):
        folder.mkdir(parents=True)
    shutil.copy(ROOT / "tests" / "mutate.sh", repo / "tests")
    (repo / "bin" / "mutmut").write_text(_REPORT)
    (repo / "bin" / "mutmut").chmod(0o755)
    r = subprocess.run([repo / "tests" / "mutate.sh", "x"], capture_output=True, text=True,
                       timeout=30, check=False,
                       env={**os.environ, "HOME": str(home), "DISPLAY": ":7", "REAL": str(ROOT),
                            "PATH": f"{repo / 'bin'}{os.pathsep}{os.environ['PATH']}", **env})
    return r, repo


@linux_only
@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_the_jail_holds_what_it_says_it_holds(tmp_path):
    r, repo = _mutate(tmp_path, FSO_HARNESS_MUTATE_UNLIMITED="1")
    assert r.returncode == 0, r.stderr
    got = json.loads((repo / "mutants" / "report.json").read_text())
    assert got.pop("pids") <= 3                  # bwrap and the stand-in, none of the user's
    assert got.pop("tmp") in ([".X11-unix"], [".X11-unix", tmp_path.parts[2]],
                              [tmp_path.parts[2], ".X11-unix"])    # and the path to the repository
    assert got == {"run": ["fso-harness-mutation-jail"], "first": "bwrap", "links": ["lo"],
                   "x11": [], "display": None, "disk": False, "root": False,
                   "caches": ["written-by-a-mutant"]}
    assert os.listdir(tmp_path / "home" / ".cache") == ["real"]


@linux_only
@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs bubblewrap")
def test_no_mutation_run_without_a_memory_limit(tmp_path):
    limits = [Path("/sys/fs/cgroup") / p / "memory.max" for p in _own_groups()]
    limited = any(f.exists() and f.read_text().strip() != "max" for f in limits)
    r, repo = _mutate(tmp_path)
    assert (r.returncode == 0) is limited
    assert limited or "bounded-run" in r.stderr
    assert (repo / "mutants").exists() is limited


def _own_groups() -> list[Path]:
    """This process's control group and those it is in, without the leading slash."""
    line = next(x for x in Path("/proc/self/cgroup").read_text().splitlines()
                if x.startswith("0::"))
    own = Path(line[3:].strip("/"))
    return [p for p in (own, *own.parents) if str(p) != "."]


# ---- cleanup ---------------------------------------------------------------------------------

@pytest.mark.parametrize("answer, warns", [(0, False), (5, False), (1, True), (None, True)])
def test_forgetting_a_slice_stops_it_and_deletes_only_its_own_limit(monkeypatch, tmp_path, answer,
                                                                    warns):
    asked = []

    def run(cmd, **kw):
        asked.append(cmd)
        if answer is None:
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, answer, stderr="no")
    monkeypatch.setattr(conftest.subprocess, "run", run)
    control = tmp_path / "systemd" / "user.control"
    for name in ("app-fsohtest7.slice.d", "app-theirs.slice.d"):
        (control / name).mkdir(parents=True)
        (control / name / "50-MemoryMax.conf").touch()
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        conftest.forget_slice("app-fsohtest7.slice", str(tmp_path))
    assert bool(said) is warns                   # a stop that failed is said, and deletes as well
    assert asked == [["systemctl", "--user", "stop", "app-fsohtest7.slice"]]
    assert [p.name for p in control.iterdir()] == ["app-theirs.slice.d"]


@pytest.mark.parametrize("name", ["app.slice", "app-fsoharness.slice", "session.slice",
                                  "app-fsohtest7.slice.d/../x.slice", "app-fsohtest.slice"])
def test_no_slice_but_a_tests_own_is_ever_stopped(monkeypatch, tmp_path, name):
    monkeypatch.setattr(conftest.subprocess, "run", lambda *a, **kw: pytest.fail("ran"))
    with pytest.raises(ValueError, match="own slice"):
        conftest.forget_slice(name, str(tmp_path))
    assert re.fullmatch(r"app-fsohtest\d+\.slice", conftest.TEST_SLICE)


@linux_only
def test_a_process_group_is_killed_only_while_its_leader_holds_the_number(monkeypatch):
    # the leader ends with 3 and leaves a child behind in its group
    proc = subprocess.Popen(["sh", "-c", "sleep 60 & echo $!; exit 3"], start_new_session=True,
                            stdout=subprocess.PIPE, text=True)
    left = int(proc.stdout.readline())
    assert conftest.exit_code(proc, 10) == 3
    assert proc.returncode is None               # not reaped: the number is still its own
    conftest.end_group(proc)
    end = time.monotonic() + 5
    while not conftest.platform.procs.gone(left) and time.monotonic() < end:
        time.sleep(0.05)
    assert conftest.platform.procs.gone(left)
    proc.stdout.close()
    monkeypatch.setattr(conftest.os, "killpg", lambda *a: pytest.fail("signalled a reaped number"))
    conftest.end_group(proc)
