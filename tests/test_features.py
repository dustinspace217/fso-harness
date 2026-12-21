"""Consistency between fsoctl and the bridge: hook names, and the bridge's file caps that fsoctl
reads up to."""
import os
import re
from pathlib import Path

import pytest

from fsoctl import features, launcher, observe, release
from fsoctl.errors import HarnessError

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
    only = re.search(r"^H\.STANDALONE_HOOKS = \{(.*)\}$", lua, re.M).group(1)
    assert tuple(re.findall(r'\["(On [^"]+)"\] = true', only)) == features.STANDALONE_HOOKS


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


def test_a_new_lua_name_rescans_cached_builds(tmp_runtime, tmp_path, monkeypatch):
    """The same for LUA_NAMES, where a stale answer would refuse a good build (issue #74 QA
    TA-9): the name must be part of the cache key."""
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0-seed\0AllowedInCampaign\0")
    monkeypatch.setattr(features, "LUA_NAMES", ())
    assert features.of(str(exe))["names"] == {}
    monkeypatch.setattr(features, "LUA_NAMES", ("AllowedInCampaign",))
    assert features.of(str(exe))["names"] == {"AllowedInCampaign": True}


def test_a_cached_answer_without_names_is_scanned_again(tmp_runtime, tmp_path):
    """QA CR-5/TA-10: an entry whose "names" is missing or not a dict is never returned."""
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0-seed\0AllowedInCampaign\0")
    key = features._key(exe)
    cache = features.paths.runtime_root() / features._CACHE
    for bad in (None, ["AllowedInCampaign"]):
        entry = {"flags": {"-seed": True}, "hooks": [], "scanned": True}
        if bad is not None:
            entry["names"] = bad
        features._store(cache, {key: entry})
        assert features.of(str(exe))["names"] == {"AllowedInCampaign": True}


def test_a_scanned_build_without_the_name_is_refused_campaign_end_to_end(tmp_runtime, tmp_path):
    """issue #74 QA WP-8: a real file through the real features.of into _check_campaign."""
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0On Ship Damage\0")
    req = launcher.LaunchRequest(binary=str(exe), campaign="FreeSpace2", pilot_mode="create")
    with pytest.raises(HarnessError) as e:
        launcher._check_campaign(req)
    assert "2023-08" in e.value.message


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


@pytest.mark.parametrize("damage", [
    {"hooks": [["On Ship Damage"]]}, {"hooks": [5]}, {"hooks": ["Not A Hook"]},
    {"scanned": None}, {"scanned": "yes"}, {"sha12": 5}, {"sha12": ["0123456789ab"]},
    {"sha12": None}, {"stamp": 5}, {"stamp": [1, 2, 3]}, {"stamp": [1, 2, 3, "x"]},
    {"stamp": None}])
def test_a_cached_answer_with_a_field_of_the_wrong_shape_is_scanned_again(tmp_runtime, tmp_path,
                                                                          damage):
    """QA HF-3: the launch now decides on "hooks" (its elements), "scanned" and "sha12" of a
    cached answer; one that is damaged must be scanned again, not handed on (a list in "hooks"
    raised TypeError at every launch of that file; a missing "scanned" read as scanned)."""
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"\0-seed\0On Ship Damage\0AllowedInCampaign\0")
    fresh = features.of(str(exe))
    assert fresh["hooks"] == ["On Ship Damage"] and fresh["scanned"] is True
    cache = features.paths.runtime_root() / features._CACHE
    entry = {**fresh, **damage}
    for key, value in damage.items():
        if value is None:                # None stands for "the field is missing"
            del entry[key]
    features._store(cache, {features._key(exe): entry})
    assert features.of(str(exe)) == fresh
