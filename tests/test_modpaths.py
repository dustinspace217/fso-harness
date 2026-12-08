"""Mod subfolders and extra mod folders (fsoctl/modpaths.py, 2026-12-08).

Reported by a mod developer on a Knossos library: a Nebula package keeps its data one level
down (FS2/trollferno-1.0.0/trollferno/data), and an engine fork's package (Open FreeSpace)
lives in the library's bin folder, outside FS2PATH. These tests pin three things:
1. nothing changes for a plain name with $FSO_HARNESS_MOD_PATHS unset (the engine gets the
   same -mod text as before);
2. the caller can name a subfolder and a mod in an extra folder, and every place that turns a
   mod name into a folder (argv, qtFRED, sandbox binds, validate, api_docs, find_mission)
   finds it in the same place;
3. the caller still cannot write its own way out (".." and friends stay refused; only the
   harness builds the "../" path, after it has found the mod).
"""
import json
import os
from pathlib import Path

import pytest

from fsoctl import docs, fred, launcher, modpaths, paths, sandbox, session, validate
from fsoctl.errors import EXIT_USAGE, HarnessError
from fsoctl.launcher import LaunchRequest

ENV = modpaths.MOD_PATHS_ENV


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A Knossos-shaped library: FS2 (FS2PATH) with a plain mod and a Nebula package, and a
    bin folder beside it holding an engine-fork package. Returns (fs2, bin)."""
    monkeypatch.delenv(ENV, raising=False)
    lib = tmp_path / "FreeSpace"
    fs2 = lib / "FS2"
    (fs2 / "MVPS-4.7.3" / "data").mkdir(parents=True)
    (fs2 / "trollferno-1.0.0" / "trollferno" / "data" / "missions").mkdir(parents=True)
    (lib / "bin" / "OFP-26.3.0-20261130" / "data" / "tables").mkdir(parents=True)
    return fs2, lib / "bin"


def _sess(fs2: Path, mods: list[str], mod_paths: list[str] | None = None, **kw):
    base = dict(kind="game", binary="/x/fs2_open", fs2path=str(fs2), mods=mods, mission=None,
                renderer="opengl", width=1280, height=720, switches={}, allow_eval=False,
                extra_args=[], mod_paths=mod_paths or [])
    base.update(kw)
    return session.new_session(**base)


def _mod_arg(argv: list[str]) -> str:
    return argv[argv.index("-mod") + 1]


# ---- 1. unchanged for existing installs ------------------------------------------------------

def test_plain_names_without_extra_folders_give_the_engine_the_same_text(tmp_runtime, library):
    fs2, _ = library
    argv = launcher.build_argv(_sess(fs2, ["MVPS-4.7.3", "A,B", "NotInstalled"]))
    assert _mod_arg(argv) == f"{paths.BRIDGE_MOD},MVPS-4.7.3,A,B,NotInstalled"


def test_unset_or_empty_variable_means_no_extra_folders(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    assert modpaths.extra_roots() == []
    monkeypatch.setenv(ENV, "")
    assert modpaths.extra_roots() == []


def test_a_record_written_before_mod_paths_existed_still_loads(tmp_runtime, library):
    fs2, _ = library
    s = _sess(fs2, ["MVPS-4.7.3"])
    record_path = paths.session_dir(s.id) / "session.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    del record["mod_paths"]
    record_path.write_text(json.dumps(record), encoding="utf-8")
    loaded = session.load(s.id)
    assert loaded.mod_paths == []
    assert _mod_arg(launcher.build_argv(loaded)) == f"{paths.BRIDGE_MOD},MVPS-4.7.3"


def test_fs2path_wins_over_an_extra_folder_with_the_same_mod(library):
    fs2, bin_ = library
    (bin_ / "MVPS-4.7.3").mkdir()
    assert modpaths.locate(str(fs2), [str(bin_)], "MVPS-4.7.3") == fs2 / "MVPS-4.7.3"


def test_a_mod_found_nowhere_is_reported_against_fs2path(library):
    fs2, bin_ = library
    assert modpaths.locate(str(fs2), [str(bin_)], "Missing") == fs2 / "Missing"


@pytest.mark.symlinks
def test_a_dangling_link_in_fs2path_still_counts_as_fs2paths(library):
    # Before extra folders existed a dangling link named the mod in FS2PATH; an extra folder
    # with the same name must not take it over silently.
    fs2, bin_ = library
    (bin_ / "Gone").mkdir()
    os.symlink(fs2 / "nowhere", fs2 / "Gone")
    assert modpaths.locate(str(fs2), [str(bin_)], "Gone") == fs2 / "Gone"


# ---- 2. subfolders and extra folders are found everywhere -----------------------------------

def test_a_nebula_package_subfolder_is_passed_as_written(tmp_runtime, library):
    fs2, _ = library
    launcher._check_folders(LaunchRequest(binary="x", mods=["trollferno-1.0.0/trollferno"]))
    argv = launcher.build_argv(_sess(fs2, ["trollferno-1.0.0/trollferno"]))
    assert _mod_arg(argv) == f"{paths.BRIDGE_MOD},trollferno-1.0.0/trollferno"


def test_a_mod_in_an_extra_folder_gets_a_path_that_reaches_it(tmp_runtime, library):
    fs2, bin_ = library
    s = _sess(fs2, ["trollferno-1.0.0/trollferno", "MVPS-4.7.3", "OFP-26.3.0-20261130"],
              mod_paths=[str(bin_)])
    parts = _mod_arg(launcher.build_argv(s)).split(",")
    assert parts[:3] == [paths.BRIDGE_MOD, "trollferno-1.0.0/trollferno", "MVPS-4.7.3"]
    # The engine opens <working folder>/<part>: that must be the package in bin.
    assert ".." in parts[3]
    assert (fs2 / parts[3]).resolve() == (bin_ / "OFP-26.3.0-20261130").resolve()


def test_the_path_is_built_from_a_shadow_working_folder_too(tmp_runtime, library):
    # api_docs and frame_stats run the engine in a shadow folder under the runtime root; the
    # relative path must start there, not at FS2PATH.
    fs2, bin_ = library
    shadow = paths.runtime_root() / "shadows" / "ab"
    shadow.mkdir(parents=True)
    s = _sess(fs2, ["OFP-26.3.0-20261130"], mod_paths=[str(bin_)], cwd=str(shadow))
    part = _mod_arg(launcher.build_argv(s)).split(",")[1]
    assert (shadow / part).resolve() == (bin_ / "OFP-26.3.0-20261130").resolve()


def test_qtfred_gets_the_same_mod_paths(tmp_runtime, library):
    fs2, bin_ = library
    (bin_ / "OFP-26.3.0-20261130" / "data" / "missions").mkdir()
    (bin_ / "OFP-26.3.0-20261130" / "data" / "missions" / "m.fs2").write_text("x", "utf-8")
    s = _sess(fs2, ["OFP-26.3.0-20261130"], mod_paths=[str(bin_)], kind="qtfred",
              binary="/x/qtfred", mission="m.fs2")
    argv = launcher.build_argv(s)
    assert (fs2 / _mod_arg(argv)).resolve() == (bin_ / "OFP-26.3.0-20261130").resolve()
    found = argv[argv.index("-start_mission") + 1]
    assert Path(found) == bin_ / "OFP-26.3.0-20261130" / "data" / "missions" / "m.fs2"


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_symlinked_game_folder_walks_dotdot_through_its_real_parent(tmp_runtime, library,
                                                                     tmp_path):
    # Linux walks ".." through a folder's real parent, and the engine's getcwd is the real
    # path, so the relative path must be built from the resolved working folder.
    fs2, bin_ = library
    link = tmp_path / "elsewhere" / "FS2link"
    link.parent.mkdir()
    os.symlink(fs2, link)
    s = _sess(link, ["OFP-26.3.0-20261130"], mod_paths=[str(bin_)])
    part = _mod_arg(launcher.build_argv(s)).split(",")[1]
    real_cwd = os.path.realpath(link)
    assert os.path.realpath(os.path.join(real_cwd, part)) == os.path.realpath(
        bin_ / "OFP-26.3.0-20261130")


@pytest.mark.symlinks
def test_windows_builds_the_path_from_the_written_folders(library, tmp_path, monkeypatch):
    # Windows removes ".." from the text (platform.DOTDOT_LEXICAL): there the path starts at
    # the working folder as written, even when it is a link.
    fs2, bin_ = library
    link = tmp_path / "elsewhere" / "FS2link"
    link.parent.mkdir()
    os.symlink(fs2, link)
    monkeypatch.setattr(modpaths.platform, "DOTDOT_LEXICAL", True)
    got = modpaths.engine_parts(str(link), [str(bin_)], str(link), ["OFP-26.3.0-20261130"])
    assert got == [os.path.relpath(os.path.abspath(bin_ / "OFP-26.3.0-20261130"),
                                   os.path.abspath(link))]


def test_another_drive_is_refused_naming_the_variable(library, monkeypatch):
    fs2, bin_ = library

    def no_path(*_a, **_k):
        raise ValueError("path is on mount 'D:', start on mount 'C:'")
    monkeypatch.setattr(modpaths.os.path, "relpath", no_path)
    with pytest.raises(HarnessError) as e:
        modpaths.engine_parts(str(fs2), [str(bin_)], str(fs2), ["OFP-26.3.0-20261130"])
    assert e.value.code == EXIT_USAGE and ENV in e.value.hint


@pytest.mark.linux
def test_the_sandbox_binds_extra_folder_mods_and_subfolders(library):
    fs2, bin_ = library
    got = sandbox.mod_targets(str(fs2), ["MVPS-4.7.3,OFP-26.3.0-20261130",
                                         "trollferno-1.0.0/trollferno"], [str(bin_)])
    assert got == [str((bin_ / "OFP-26.3.0-20261130").resolve())]


@pytest.mark.linux
def test_the_sandbox_still_never_binds_an_escape(library):
    fs2, bin_ = library
    assert sandbox.mod_targets(str(fs2), ["../bin/OFP-26.3.0-20261130", "a/../..", "/etc"],
                               [str(bin_)]) == []


def test_validate_finds_subfolders_and_extra_folder_mods(library, monkeypatch):
    fs2, bin_ = library
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setenv(ENV, str(bin_))
    validate._check_mods(["trollferno-1.0.0/trollferno", "OFP-26.3.0-20261130,MVPS-4.7.3"])
    with pytest.raises(HarnessError) as e:
        validate._check_mods(["OFP-26.3.0-20261130", "trollferno-1.0.0/nope"])
    assert e.value.code == EXIT_USAGE and "trollferno-1.0.0/nope" in e.value.message
    assert "OFP-26.3.0-20261130'" not in e.value.message.split(":")[-1]


def test_api_docs_fingerprints_an_extra_folder_mod(library, monkeypatch):
    # A changed table in the fork's package must change the api_docs cache key.
    fs2, bin_ = library
    table = bin_ / "OFP-26.3.0-20261130" / "data" / "tables" / "x.tbl"
    table.write_text("a", encoding="utf-8")
    monkeypatch.setenv(ENV, str(bin_))
    got = docs._mod_fingerprint(fs2, ["OFP-26.3.0-20261130"])
    assert [entry[0] for entry in got] == [str(table)]


def test_api_docs_keeps_fs2path_relative_keys_for_fs2path_mods(library, monkeypatch):
    # Unchanged cache keys for existing installs: FS2PATH mods are still keyed relative to it.
    fs2, _ = library
    (fs2 / "MVPS-4.7.3" / "data" / "tables").mkdir()
    (fs2 / "MVPS-4.7.3" / "data" / "tables" / "y.tbl").write_text("b", encoding="utf-8")
    monkeypatch.delenv(ENV, raising=False)
    got = docs._mod_fingerprint(fs2, ["MVPS-4.7.3"])
    assert [entry[0] for entry in got] == [str(Path("MVPS-4.7.3/data/tables/y.tbl"))]


def test_find_mission_searches_subfolders_and_extra_folders(library, monkeypatch):
    fs2, bin_ = library
    nested = fs2 / "trollferno-1.0.0" / "trollferno" / "data" / "missions" / "t.fs2"
    nested.write_text("troll", encoding="utf-8")
    (bin_ / "OFP-26.3.0-20261130" / "data" / "missions").mkdir()
    fork = bin_ / "OFP-26.3.0-20261130" / "data" / "missions" / "o.fs2"
    fork.write_text("ofp", encoding="utf-8")
    monkeypatch.setenv(ENV, str(bin_))
    mods = ["trollferno-1.0.0/trollferno", "OFP-26.3.0-20261130"]
    assert fred.find_mission("t.fs2", mods, fs2) == (b"troll", str(nested))
    assert fred.find_mission("o.fs2", mods, fs2) == (b"ofp", str(fork))


# ---- 3. the caller still cannot write its own way out ---------------------------------------

@pytest.mark.parametrize("value", ["relative/bin", "{missing}"])
def test_a_bad_extra_folder_entry_stops_the_launch_check(library, monkeypatch, value):
    fs2, bin_ = library
    monkeypatch.setenv(ENV, os.pathsep.join([str(bin_), value.format(missing=fs2 / "nope")]))
    with pytest.raises(HarnessError) as e:
        launcher._check_folders(LaunchRequest(binary="x", mods=["MVPS-4.7.3"]))
    assert e.value.code == EXIT_USAGE and ENV in e.value.message


def test_extra_folders_keep_their_order(library, tmp_path, monkeypatch):
    fs2, bin_ = library
    second = tmp_path / "second"
    (second / "OFP-26.3.0-20261130").mkdir(parents=True)
    monkeypatch.setenv(ENV, os.pathsep.join([str(second), str(bin_)]))
    roots = modpaths.extra_roots()
    assert roots == [str(second), str(bin_)]
    assert modpaths.locate(str(fs2), roots, "OFP-26.3.0-20261130") == \
        second / "OFP-26.3.0-20261130"


def test_the_launch_stores_the_extra_folders_in_the_record(tmp_runtime, library, monkeypatch):
    # The runner and later verbs read the record, not the environment, so the folders the
    # launch found a mod in must be stored with the session.
    fs2, bin_ = library
    monkeypatch.setenv(ENV, str(bin_))
    s = _sess(fs2, ["OFP-26.3.0-20261130"], mod_paths=modpaths.extra_roots())
    assert session.load(s.id).mod_paths == [str(bin_)]
