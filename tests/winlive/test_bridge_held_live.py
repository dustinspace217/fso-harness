"""The bridge a live session uses cannot be replaced, whoever asks (issue #94), on real Windows: the
guard is Windows' own refusal to rename a folder with an open file in it."""
import os
import signal
import subprocess
import sys
import threading

import pytest

from fsoctl import bridge_install, paths
from fsoctl.errors import EXIT_REFUSED, HarnessError

# What a session's runner does, in a process of its own: hold the bridge until told to end.
HOLD = """
import sys
from pathlib import Path
from fsoctl import bridge_install
with bridge_install.keep_open(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.readline()
"""


def _line(process):
    """Return the next line `process` prints; "" when it says nothing for 30 s (it is ended)."""
    timer = threading.Timer(30, process.kill)
    timer.start()
    try:
        return process.stdout.readline().strip()
    finally:
        timer.cancel()


@pytest.mark.parametrize("ends", ["by itself", "killed"])
def test_a_bridge_another_process_holds_is_not_replaced(tmp_path, tmp_runtime, monkeypatch,
                                                        child_env, ends):
    # another runtime root's session: this root's list of sessions does not show it
    monkeypatch.setattr(bridge_install.scope, "active_units", lambda: [])
    fs2 = tmp_path / "game"
    fs2.mkdir()
    bridge_install.install(fs2)
    target = fs2 / paths.BRIDGE_MOD
    lua = target / "data" / "scripts" / "fsoharness.lua"
    holder = subprocess.Popen([sys.executable, "-c", HOLD, str(fs2)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=child_env)
    try:
        assert _line(holder) == "held"
        # the same version goes on beside it, and can be held twice
        assert bridge_install.install(fs2)["updated"] is False
        bridge_install.keep_open(fs2).close()
        lua.write_text("-- another version", encoding="utf-8")     # now it is out of date
        with pytest.raises(HarnessError) as e:
            bridge_install.install(fs2)
        assert e.value.code == EXIT_REFUSED
        assert "in use" in e.value.message
        assert lua.read_text(encoding="utf-8") == "-- another version"      # all as it was
        assert [p.name for p in fs2.iterdir()] == [paths.BRIDGE_MOD]        # no temp folder left
        if ends == "killed":
            holder.kill()
        else:
            holder.stdin.write("\n")
            holder.stdin.flush()
        assert (holder.wait(timeout=30) == 0) == (ends == "by itself")
        assert bridge_install.install(fs2)["updated"] is True
        assert lua.read_text(encoding="utf-8") != "-- another version"
    finally:
        holder.kill()
        holder.wait(timeout=30)
        holder.stdin.close()
        holder.stdout.close()


# The runner's part of the hold: a file marked as inherited, and a child started as the engine is.
RUNNER = """
import os, subprocess, sys
from pathlib import Path
from fsoctl import bridge_install
held = bridge_install.keep_open(Path(sys.argv[1]))
os.set_inheritable(held.fileno(), True)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=False,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
print(child.pid, flush=True)
sys.stdin.readline()
"""


def test_the_engine_holds_the_bridge_when_its_runner_has_died(tmp_path, tmp_runtime, monkeypatch,
                                                              child_env):
    monkeypatch.setattr(bridge_install.scope, "active_units", lambda: [])
    fs2 = tmp_path / "game"
    fs2.mkdir()
    bridge_install.install(fs2)
    lua = fs2 / paths.BRIDGE_MOD / "data" / "scripts" / "fsoharness.lua"
    runner = subprocess.Popen([sys.executable, "-c", RUNNER, str(fs2)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env=child_env)
    engine = int(_line(runner))
    try:
        runner.kill()
        runner.wait(timeout=30)
        lua.write_text("-- another version", encoding="utf-8")
        with pytest.raises(HarnessError) as e:
            bridge_install.install(fs2)
        assert e.value.code == EXIT_REFUSED
    finally:
        os.kill(engine, signal.SIGTERM)         # TerminateProcess on Windows
        runner.stdin.close()
        runner.stdout.close()
    # free as soon as the engine is gone (install waits a moment for a file just let go)
    assert bridge_install.install(fs2)["updated"] is True
