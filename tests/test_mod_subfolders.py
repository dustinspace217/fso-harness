"""Mod subfolders: --mods may name a folder inside a mod folder (paths.check_mod_part, 2026-12-08).

Reported by a mod developer on a Knossos library: a Nebula package keeps its data one level
down (FS2/trollferno-1.0.0/trollferno/data), and the launch refused "trollferno-1.0.0/trollferno"
as "not a plain folder name". The engine joins its working folder and each -mod part as written
(cfilesystem.cpp, cf_add_mod_roots), so the harness only had to stop refusing "/". These tests
pin that (1) a subfolder is accepted and reaches the engine as written, (2) every place that
turns a mod name into a folder finds it (sandbox binds, validate, api_docs fingerprint, mission
lookup, qtFRED), and (3) the caller still cannot write its way out of FS2PATH.
"""
import os
from pathlib import Path

import pytest

from fsoctl import docs, fred, launcher, paths, sandbox, session, validate
from fsoctl.errors import EXIT_LAUNCH, EXIT_USAGE, HarnessError

PKG = "trollferno-1.0.0/trollferno"


@pytest.fixture
def fs2(tmp_path):
    """A Knossos-shaped FS2PATH with a plain mod and a Nebula package (data one level down)."""
    root = tmp_path / "FS2"
    (root / "MVPS-4.7.3" / "data").mkdir(parents=True)
    (root / PKG / "data" / "missions").mkdir(parents=True)
    (root / PKG / "data" / "tables").mkdir(parents=True)
    return root


def _sess(fs2: Path, mods: list[str], **kw):
    base = dict(kind="game", binary="/x/fs2_open", fs2path=str(fs2), mods=mods, mission=None,
                renderer="opengl", width=1280, height=720, switches={}, allow_eval=False,
                extra_args=[])
    base.update(kw)
    return session.new_session(**base)


# ---- 1. accepted, and passed to the engine as written ---------------------------------------

@pytest.mark.parametrize("part", ["MVPS-4.7.3", PKG, "lib/pkg/deeper", "XL Mod", "X",
                                  "my mod (v2)/Sub.Folder", "a.b/c d"])
def test_subfolders_and_ordinary_names_are_accepted(part):
    paths.check_mod_part(part)       # returns, raises nothing


def test_a_subfolder_reaches_the_engine_as_written(tmp_runtime, fs2):
    launcher._check_folders(launcher.LaunchRequest(binary="x", mods=[f"MVPS-4.7.3,{PKG}"]))
    argv = launcher.build_argv(_sess(fs2, ["MVPS-4.7.3", PKG]))
    assert argv[argv.index("-mod") + 1] == f"{paths.BRIDGE_MOD},MVPS-4.7.3,{PKG}"


# ---- 2. every consumer finds the subfolder ---------------------------------------------------

def test_qtfred_finds_a_mission_in_a_subfolder(tmp_runtime, fs2):
    mission = fs2 / PKG / "data" / "missions" / "t.fs2"
    mission.write_text("x", encoding="utf-8")
    s = _sess(fs2, [PKG], kind="qtfred", binary="/x/qtfred", mission="t.fs2")
    argv = launcher.build_argv(s)
    assert argv[argv.index("-mod") + 1] == PKG
    assert argv[argv.index("-start_mission") + 1] == str(mission)


def test_validate_finds_a_subfolder_mod_and_reports_a_missing_one(fs2, monkeypatch):
    monkeypatch.setenv("FS2PATH", str(fs2))
    validate._check_mods([PKG, "MVPS-4.7.3"])
    with pytest.raises(HarnessError) as e:
        validate._check_mods(["trollferno-1.0.0/nope"])
    assert e.value.code == EXIT_USAGE and "trollferno-1.0.0/nope" in e.value.message


def test_find_mission_searches_a_subfolder(fs2):
    mission = fs2 / PKG / "data" / "missions" / "t.fs2"
    mission.write_text("troll", encoding="utf-8")
    assert fred.find_mission("t.fs2", [PKG], fs2) == (b"troll", str(mission))


def test_a_changed_table_in_a_subfolder_changes_the_api_docs_cache_key(fs2, tmp_path,
                                                                       monkeypatch):
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    binary = tmp_path / "fs2_open"                 # cache_dir hashes the binary's bytes
    binary.write_bytes(b"engine")
    table = fs2 / PKG / "data" / "tables" / "x.tbl"
    table.write_text("a", encoding="utf-8")
    before = docs.cache_dir(str(binary), [PKG])
    table.write_text("ab", encoding="utf-8")       # a different size: the fingerprint changes
    assert docs.cache_dir(str(binary), [PKG]) != before
    assert [k for k, _, _ in docs._mod_fingerprint(fs2, [PKG])] == \
        [str(Path(PKG) / "data" / "tables" / "x.tbl")]


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_sandbox_binds_a_subfolder_whose_package_is_a_link_out_of_fs2path(fs2, tmp_path):
    # A package folder in FS2PATH may be a link into another library; the sandbox must bind
    # the real subfolder, or the engine inside finds nothing there.
    lib = tmp_path / "library" / "tvwp-1.0.1"
    (lib / "tvwp_core" / "data").mkdir(parents=True)
    os.symlink(lib, fs2 / "tvwp-1.0.1")
    got = sandbox.mod_targets(str(fs2), ["MVPS-4.7.3,tvwp-1.0.1/tvwp_core", PKG])
    assert got == [str((lib / "tvwp_core").resolve())]


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_sandbox_never_follows_a_link_below_a_packages_top_folder(fs2, tmp_path):
    # QA SA-1: a link INSIDE a package (planted by a mod archive, say) must not make the sandbox
    # bind what it points at; before subfolders only a top-level FS2PATH entry, which the user
    # places, could be followed. Here pkg/rootlink -> / would have bound the whole disk.
    # Refused, not skipped (cross-family XFA-1): skipped, the engine would run without the mod.
    os.symlink("/", fs2 / "MVPS-4.7.3" / "rootlink")
    (tmp_path / "elsewhere" / "data").mkdir(parents=True)
    os.symlink(tmp_path / "elsewhere", fs2 / "MVPS-4.7.3" / "out")
    for name in ("MVPS-4.7.3/rootlink", "MVPS-4.7.3/out"):
        with pytest.raises(HarnessError) as e:
            sandbox.mod_targets(str(fs2), [name])
        assert e.value.code == EXIT_LAUNCH
        assert e.value.message == (f"mod {name!r} goes through a link inside 'MVPS-4.7.3', "
                                   "which the sandbox does not follow")


@pytest.mark.linux
def test_the_sandbox_never_binds_an_escape_written_as_a_subfolder(fs2, tmp_path):
    (tmp_path / "beside").mkdir()
    assert sandbox.mod_targets(str(fs2), ["MVPS-4.7.3/../../beside", "a/..", "/etc", "a//b"]) \
        == []


# ---- 3. still refused, with the same reasons --------------------------------------------------

@pytest.mark.parametrize("part", ["..", "a/..", "a/../b", "../x", "/abs", "a//b", "a/", "a\\b",
                                  "a/C:x", "a/. ", "a/...", "a\0b", ""])
def test_an_escape_inside_a_subfolder_is_refused_with_its_reason(part):
    with pytest.raises(HarnessError) as e:
        paths.check_mod_part(part)
    assert e.value.code == EXIT_USAGE
    # Exact sentences (mutation pass MU-4): the agent reads the hint to correct itself.
    assert e.value.message == f"mod name {part!r} is not a folder path inside FS2PATH"
    assert e.value.hint == ("name a mod folder in FS2PATH (e.g. MVPS-4.7.3), or a folder inside "
                            "one with / (e.g. trollferno-1.0.0/trollferno); no '..', '\\', ':' "
                            "or leading '/'")
