"""The bridge a live session uses cannot be replaced, whoever asks (issue #94), on real Windows: the
guard is Windows' own refusal to rename a folder with an open file in it."""
import subprocess
import sys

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
        assert holder.stdout.readline().strip() == "held"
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
        holder.wait(timeout=30)
        assert bridge_install.install(fs2)["updated"] is True
        assert lua.read_text(encoding="utf-8") != "-- another version"
    finally:
        holder.kill()
        holder.wait(timeout=30)
        holder.stdin.close()
        holder.stdout.close()
