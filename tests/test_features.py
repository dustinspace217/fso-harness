"""Consistency between fsoctl and the bridge: hook names, and the bridge's file caps that fsoctl
reads up to."""
import os
import re
from pathlib import Path

import pytest

from fsoctl import features, observe
from tests.release_layout import release

REPO = Path(__file__).resolve().parents[1]


def test_the_three_hook_lists_agree():
    """features.HOOKS (what is scanned for), the bridge's H.HOOK_FNS keys (what it can subscribe)
    and the Lua tests' ALL_HOOKS must name the same hooks: a name missing or misspelled in one
    shows as "not in this build" for good, the symptom that hid the userdata bug (QA TA-19)."""
    lua = (REPO / "fsoctl/bridge/fso_harness_bridge/data/scripts/fsoharness.lua").read_text()
    block = lua[lua.index("H.HOOK_FNS = {"):]
    block = block[:block.index("\n}\n")]
    bridge = set(re.findall(r'^\t\["(On [^"]+)"\]\s*=', block, re.M))
    run = (REPO / "tests/lua/run.lua").read_text()
    all_hooks = set(re.findall(r'"(On [^"]+)"', run[run.index("local ALL_HOOKS"):].split("}")[0]))
    assert bridge, "no hooks found in H.HOOK_FNS: the pattern no longer matches the bridge"
    assert bridge == set(features.HOOKS) == all_hooks, (bridge, set(features.HOOKS), all_hooks)


def test_fsoctl_reads_as_many_files_as_the_bridge_may_write():
    """observe reads trace-NNNN and events-NNNN files up to a count that must equal the bridge's
    caps: fewer and the last files are never read, silently (QA CR-15 changed both)."""
    lua = (REPO / "fsoctl/bridge/fso_harness_bridge/data/scripts/fsoharness.lua").read_text()
    trace = int(re.search(r"^H\.TRACE_MAX_CHUNKS = (\d+)", lua, re.M).group(1))
    events = int(re.search(r"^H\.EVFILE_MAX_CHUNKS = (\d+)", lua, re.M).group(1))
    chunk = int(re.search(r"^H\.EVFILE_CHUNK = (\d+)", lua, re.M).group(1))
    assert (trace, events, chunk) == (observe.TRACE_FILES, observe.EVENT_FILES,
                                      observe.EVENT_CHUNK)


def test_the_cache_answer_is_not_reused_once_fsoctl_looks_for_other_names(tmp_runtime, tmp_path,
                                                                         monkeypatch):
    """A cached scan lists only the names looked for when it was made; once fsoctl adds a hook,
    a cached build must be scanned again, or the new hook reads as missing for good (QA CR-6)."""
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0On Ship Damage\0On Load Complete\0")
    monkeypatch.setattr(features, "HOOKS", ("On Ship Damage",))
    assert features.of(str(exe))["hooks"] == ["On Ship Damage"]
    monkeypatch.setattr(features, "HOOKS", ("On Ship Damage", "On Load Complete"))
    assert features.of(str(exe))["hooks"] == ["On Ship Damage", "On Load Complete"]


def test_a_change_of_cache_format_rescans_cached_builds(tmp_runtime, tmp_path, monkeypatch):
    """A cached answer in an older shape (no "scanned") must not be reused: an AppImage cached as
    all-absent would keep losing its seed (QA FR6-1, FR7-7)."""
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0-seed\0")
    first = features._key(exe)
    monkeypatch.setattr(features, "_FORMAT", "1")
    assert features._key(exe) != first


def test_a_release_apprun_is_scanned_through_the_engine_it_starts(tmp_runtime, tmp_path):
    """An unpacked release is launched through AppRun, a shell script that runs bin/fs2_open_*:
    the script has none of the engine's strings, so the engine itself is scanned."""
    root = tmp_path / "squashfs-root"
    (root / "bin").mkdir(parents=True)
    engine = root / "bin" / "fs2_open_25_0_1_x64_SSE2"
    engine.write_bytes(b"\0-seed\0On Ship Damage\0")
    apprun = root / "AppRun"
    apprun.write_text('#!/bin/sh\nHERE=$(dirname $(readlink -f "${0}"))\n'
                      'exec "${HERE}"/bin/fs2_open_25_0_1_x64_SSE2 $@\n')
    assert features.engine_file(apprun) == engine
    got = features.of(str(apprun))
    assert got["scanned"] is True and got["flags"]["-seed"] and got["hooks"] == ["On Ship Damage"]
    # no exec line: the single engine in bin/ is taken; no engine at all: the script itself
    apprun.write_text("#!/bin/sh\nrun it\n")
    assert features.engine_file(apprun) == engine
    engine.unlink()
    assert features.engine_file(apprun) == apprun


def test_the_interrupt_hook_maps_agree():
    """observe refuses an interrupt early and the bridge refuses it as the authority: both must
    name the same hooks (QA FR9-6)."""
    lua = (REPO / "fsoctl/bridge/fso_harness_bridge/data/scripts/fsoharness.lua").read_text()
    block = lua[lua.index("H.INTERRUPT_HOOKS = {") + len("H.INTERRUPT_HOOKS = {"):]
    block = block[:block.index("}\n\n")]
    bridge = {k: tuple(re.findall(r'"(On [^"]+)"', v))
              for k, v in re.findall(r"(\w+) = \{([^}]*)\}", block)}
    assert bridge == observe._INTERRUPT_HOOKS


def test_the_exec_line_picks_the_engine_and_only_an_apprun_gets_the_bin_guess(tmp_runtime,
                                                                              tmp_path):
    """QA FR10-3: with two engines in bin/ the exec line decides; without one, only a script
    named AppRun may guess the single engine beside it (another wrapper may run some other
    engine)."""
    apprun, engine = release(tmp_path / "r")
    (engine.parent / "fs2_open_25_0_1_x64_SSE2-FASTDBG").write_bytes(b"\0")
    assert features.engine_file(apprun) == engine                  # the exec line, not a guess
    apprun.write_text("#!/bin/sh\nrun it\n")
    assert features.engine_file(apprun) == apprun                  # two engines: no guess
    wrapper, _ = release(tmp_path / "w", apprun="#!/bin/sh\nexec gdb --args $@\n",
                         name="run-fso.sh")
    assert features.engine_file(wrapper) == wrapper                # not an AppRun: no guess


@pytest.mark.linux
def test_an_unsearchable_bin_reads_as_the_script_not_a_traceback(tmp_runtime, tmp_path):
    """QA FR10-8. Linux only: the case is made with a POSIX folder mode, which Windows does not
    honour (FR12-1); skipped for root, who ignores it. On Python 3.14+ pathlib swallows the
    error itself, so this pins the function's own handling on 3.12/3.13 (CI)."""
    if os.geteuid() == 0:
        pytest.skip("root ignores folder permissions")
    locked, _ = release(tmp_path / "l")
    (tmp_path / "l" / "bin").chmod(0)
    try:
        assert features.engine_file(locked) == locked
        assert features.of(str(locked))["scanned"] is False
    finally:
        (tmp_path / "l" / "bin").chmod(0o755)
