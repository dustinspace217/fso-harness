"""Consistency between fsoctl and the bridge: hook names, and the bridge's file caps that fsoctl
reads up to."""
import os
import re
from pathlib import Path

import pytest

from fsoctl import features, observe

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
    # a second engine in bin/ changes nothing: the exec line names the one that runs. (It also
    # means bin/ holds one engine after the unlink below, which a guess would have taken.)
    (root / "bin" / "fs2_open_25_0_1_x64_SSE2-FASTDBG").write_bytes(b"\0")
    assert features.engine_file(apprun) == engine
    # the named engine gone, or a script with no such exec line (some other wrapper): the script
    # itself, which then reads as unscanned
    engine.unlink()
    assert features.engine_file(apprun) == apprun
    apprun.write_text("#!/bin/sh\nexec gdb --args $@\n")
    assert features.engine_file(apprun) == apprun
    assert features.of(str(apprun))["scanned"] is False
    # a script carrying bytes that are not text (a self-extracting installer) is still just a
    # script: no decoding error escapes
    apprun.write_bytes(b"#!/bin/sh\n\xff\xfe\x00 payload\n")
    assert features.engine_file(apprun) == apprun
    # only the head of the file is read: an exec line beyond it is not looked for
    engine.write_bytes(b"\0-seed\0")
    line = b'exec "${HERE}"/bin/fs2_open_25_0_1_x64_SSE2 $@\n'
    apprun.write_bytes(b"#!/bin/sh\n" + b"#" * features._LAUNCHER_READ_MAX + b"\n" + line)
    assert features.engine_file(apprun) == apprun
    apprun.write_bytes(b"#!/bin/sh\n" + line)
    assert features.engine_file(apprun) == engine


@pytest.mark.linux
def test_an_unsearchable_bin_reads_as_the_script_not_a_traceback(tmp_runtime, tmp_path):
    """Linux only: the case is made with a POSIX folder mode, which Windows does not honour;
    skipped for root, who ignores it. On Python 3.14+ pathlib swallows the error itself, so this
    pins the function's own handling on 3.12/3.13 (CI)."""
    if os.geteuid() == 0:
        pytest.skip("root ignores folder permissions")
    root = tmp_path / "squashfs-root"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "fs2_open_25_0_1_x64_SSE2").write_bytes(b"\0-seed\0")
    apprun = root / "AppRun"
    apprun.write_text('#!/bin/sh\nexec "${HERE}"/bin/fs2_open_25_0_1_x64_SSE2 $@\n')
    (root / "bin").chmod(0)
    try:
        assert features.engine_file(apprun) == apprun
        assert features.of(str(apprun))["scanned"] is False
    finally:
        (root / "bin").chmod(0o755)
