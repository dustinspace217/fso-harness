"""Consistency between fsoctl and the bridge: hook names, and the bridge's file caps that fsoctl
reads up to."""
import os
import re
from pathlib import Path

import pytest

from fsoctl import features, observe, release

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
    apprun.write_text('#!/bin/sh\nHERE=$(dirname $(readlink -f "${0}"))\n'
                      'export LD_LIBRARY_PATH="${HERE}"/lib:"$LD_LIBRARY_PATH"\n'
                      'exec "${HERE}"/bin/fs2_open_25_0_1_x64_SSE2 $@\n')
    (root / "bin").chmod(0)
    try:
        assert release.engine_of(str(apprun)) == (None, None)
        assert features.of(str(apprun))["scanned"] is False
    finally:
        (root / "bin").chmod(0o755)


def test_the_optional_lua_names_are_scanned_and_reach_the_bridge(tmp_runtime, tmp_path):
    """The library functions the briefing skips may call (features.LUA_NAMES) are found in the
    image, a build without them lists none, and the bridge calls only names from that list
    (issue #60 review FR-2: a name a library lacks is fatal, so Lua cannot test for it)."""
    found = features.scan_bytes(b"\0hasCommandBriefing\0isRedAlertMission\0")
    assert found["lua"] == ["hasCommandBriefing", "isRedAlertMission"] and found["scanned"]
    assert features.scan_bytes(b"\0-seed\0")["lua"] == []
    # a real engine from 2020-2021 has these names but none of the flags or hooks (QA FR2-6)
    assert features.scan_bytes(b"\0isRedAlertMission\0")["scanned"] is True
    lua = (REPO / "fsoctl/bridge/fso_harness_bridge/data/scripts/fsoharness.lua").read_text(
        encoding="utf-8")
    # Every reference to such a name (call, index by string, alias) must come after a has_lua for
    # it inside the same state handler (QA FR2-2): the handlers are cut at each H.on_state.
    names = "|".join(features.LUA_NAMES)
    ref = re.compile(r"""\bmn\s*(?:\.\s*|\[\s*["'])(""" + names + ")")
    code = re.sub(r"--[^\n]*", "", lua)     # comments name the functions too
    seen = set()
    for chunk in code.split("H.on_state("):
        for m in ref.finditer(chunk):
            seen.add(m.group(1))
            gate = chunk.find(f'H.has_lua("{m.group(1)}")')
            assert 0 <= gate < m.start(), chunk[max(0, m.start() - 300):m.start() + 80]
    assert seen == set(features.LUA_NAMES), seen
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0On Ship Damage\0isRedAlertMission\0")
    assert features.of(str(exe))["lua"] == ["isRedAlertMission"]
