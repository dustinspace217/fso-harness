"""No test run may disturb the desktop of the person running it (conftest.py, the seal).

On 2026-12-21 this suite's own cleanup made the user's systemd reload 64 times in a minute under
mutmut; systemd then stopped KWin and Plasma, which logged the user out. These tests hold each of
the layers that now stand in the way: no reloading command anywhere, no address for systemd in an
ordinary run, and no mutation run outside its jail.
"""
import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import conftest

ROOT = Path(__file__).resolve().parent.parent
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux's")

# The systemctl verbs that neither reload systemd nor change what it starts. A new one is added
# here only after checking that it makes no "Reload requested" line in the journal.
SAFE_VERBS = {"show", "set-property", "is-active", "list-units", "kill", "stop",
              "is-system-running"}


class _Item:
    """A collected test, as far as conftest.is_live looks at one."""

    def __init__(self, *marks):
        self.marks = marks

    def get_closest_marker(self, name):
        return name if name in self.marks else None


def _systemctl_verbs(source: str) -> list:
    """The verb of every ["systemctl", "--user", VERB, ...] list in Python `source`; None for a
    verb that is not written out, which is how the harmful one got past a reader."""
    verbs = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.List) and node.elts and getattr(node.elts[0], "value",
                                                                None) == "systemctl":
            rest = [getattr(e, "value", None) for e in node.elts[1:]]
            words = [w for w in rest if w is None or not str(w).startswith("-")]
            verbs += words[:1]
    return verbs


def test_no_command_in_the_repository_can_make_systemd_reload():
    found = {}
    for folder in ("fsoctl", "tests", "mcp", "probes"):
        for path in (ROOT / folder).rglob("*.py"):
            verbs = _systemctl_verbs(path.read_text(encoding="utf-8"))
            if bad := [v for v in verbs if v not in SAFE_VERBS]:
                found[str(path.relative_to(ROOT))] = bad
    assert found == {}


@pytest.mark.parametrize("source, verbs", [
    ('run(["systemctl", "--user", "revert", x])', ["revert"]),
    ('for verb in ("stop", "revert"): run(["systemctl", "--user", verb, x])', [None]),
    ('run(["systemctl", "daemon-reload"])', ["daemon-reload"]),
    ('run(["systemctl", "--user", "stop", x])', ["stop"]),
    ('raise TimeoutExpired(["systemctl"], 5)', [])])
def test_the_scan_sees_the_verb(source, verbs):
    assert _systemctl_verbs(source) == verbs


@linux_only
def test_an_ordinary_run_has_no_address_for_the_desktop():
    if os.environ["XDG_RUNTIME_DIR"] != conftest._NOWHERE:
        pytest.skip("a live test was selected too, so this run is not sealed")
    for var, nowhere in conftest._SEALED.items():
        assert os.environ[var] == nowhere
    assert not Path(conftest._NOWHERE).exists()


@linux_only
@pytest.mark.skipif(shutil.which("systemctl") is None, reason="needs systemctl")
def test_a_sealed_child_process_cannot_reach_systemd():
    # `show` only reads, so this is harmless where the seal is broken; the variables are passed
    # in so that it holds whatever else was selected.
    r = subprocess.run(["systemctl", "--user", "show", "-p", "Version"], capture_output=True,
                       text=True, timeout=10, check=False, env={**os.environ, **conftest._SEALED})
    assert r.returncode != 0 and "Version=" not in r.stdout


def test_seal_and_unseal_give_back_what_was_there():
    before = {"XDG_RUNTIME_DIR": "/run/user/7", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/b",
              "A": "1"}
    env = dict(before)
    conftest.seal(env)
    assert {v: env[v] for v in conftest._SEALED} == conftest._SEALED
    conftest.seal(env)                       # an xdist worker seals what is sealed already
    conftest.unseal(env)
    assert env == before                     # and the system bus, which was not set, is not set


@pytest.mark.parametrize("mark", ["engine", "qtfred", "vulkan", "sound", "live_systemd"])
def test_one_live_test_is_enough_to_unseal(mark):
    assert conftest.is_live([_Item(), _Item(mark)])


def test_nothing_else_unseals():
    assert not conftest.is_live([_Item(), _Item("real_scope"), _Item("memcap"), _Item("slow")])


@pytest.mark.parametrize("here, environ, first, refused", [
    ("/r/mutants/tests/conftest.py", {}, "systemd", True),
    ("/r/tests/conftest.py", {"MUTANT_UNDER_TEST": ""}, "systemd", True),
    ("/r/mutants/tests/conftest.py", {"MUTANT_UNDER_TEST": "x"}, "bwrap", False),
    ("/r/tests/conftest.py", {}, "systemd", False)])
def test_mutants_run_only_in_the_jail(here, environ, first, refused):
    refusal = conftest.mutation_refusal(Path(here), environ, first)
    assert ("tests/mutate.sh" in (refusal or "")) is refused


def test_forgetting_a_slice_stops_it_and_deletes_only_its_own_limit(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(conftest.subprocess, "run", lambda cmd, **kw: asked.append(cmd))
    control = tmp_path / "systemd" / "user.control"
    for name in ("app-mine.slice.d", "app-theirs.slice.d"):
        (control / name).mkdir(parents=True)
        (control / name / "50-MemoryMax.conf").touch()
    conftest.forget_slice("app-mine.slice", str(tmp_path))
    assert asked == [["systemctl", "--user", "stop", "app-mine.slice"]]
    assert [p.name for p in control.iterdir()] == ["app-theirs.slice.d"]
