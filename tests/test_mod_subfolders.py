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
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from fsoctl import (
    docs,
    frame_stats,
    fred,
    launcher,
    model_info,
    paths,
    record,
    sandbox,
    session,
    shadowdir,
    validate,
)
from fsoctl.errors import EXIT_LAUNCH, EXIT_USAGE, HarnessError
from tests.test_vp import write_vp

# What both link refusals say. Pinned whole: an agent acts on it, and it must neither point the way
# out of the sandbox (QA CR-2) nor say how to list a folder an archive chose (QA SA-1, TA-8).
LINK_HINT = ("the link may have come with a downloaded mod: ask the user whether they made it, and "
             "do not work around this yourself (README, \"Mod folders and engine builds\")")
PKG = "trollferno-1.0.0/trollferno"
SPELLING = ("check the spelling; --mods takes folder names inside FS2PATH, a package subfolder "
            "written with / (e.g. trollferno-1.0.0/trollferno)")
UID = getattr(os, "getuid", lambda: 0)()            # no getuid on Windows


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


def test_a_subfolder_reaches_the_engine_as_written(tmp_runtime, fs2, monkeypatch):
    monkeypatch.setenv("FS2PATH", str(fs2))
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


def test_find_mods_finds_a_subfolder_mod_and_refuses_a_missing_one(fs2, monkeypatch):
    monkeypatch.setenv("FS2PATH", str(fs2))
    assert paths.find_mods([f"{PKG},MVPS-4.7.3", PKG]) == [PKG, "MVPS-4.7.3", PKG]
    # by its folder's own name, on Windows too, where any spelling of it opens
    assert paths.find_mods(["mvps-4.7.3", PKG.upper()]) == ["MVPS-4.7.3", PKG]
    with pytest.raises(HarnessError) as e:
        paths.find_mods(["MVPS-4.7.3", "trollferno-1.0.0/nope"])
    assert e.value.code == EXIT_USAGE
    assert e.value.message == "mod 'trollferno-1.0.0/nope' is not a folder in FS2PATH"
    assert e.value.hint == SPELLING
    # Mutation run 3: a bad name in the SECOND list entry is still checked.
    with pytest.raises(HarnessError) as e:
        paths.find_mods(["MVPS-4.7.3", "../FS2"])
    assert e.value.message == "mod name '../FS2' is not a folder path inside FS2PATH"
    monkeypatch.delenv("FS2PATH")
    assert paths.find_mods([]) == []                               # no mods: no folder is needed


def test_a_mod_the_engine_would_load_nothing_of_is_refused(fs2, monkeypatch):
    # QA AT-1. tvwp-1.0.1 of the owner's library holds mod.json and twelve mods one level down:
    # named by itself it loaded nothing, and the launch said nothing.
    monkeypatch.setenv("FS2PATH", str(fs2))
    for d in ("pack/b_core/DATA", "pack/a_vp", "pack/notes", "vpcs", "Upper/Data", "empty",
              "odd/x.vp", "deep/a/b/data", "movies"):
        (fs2 / d).mkdir(parents=True)
    for f in ("pack/mod.json", "pack/a_vp/x.VP", "vpcs/a.vpc", "odd/data", "movies/intro.OGG",
              "root_fs2.vp"):
        (fs2 / f).touch()
    fine = ["pack/a_vp", "pack/b_core", "vpcs", "Upper", "movies"]
    assert paths.find_mods(fine) == fine
    for mod, hint in (("pack", "2 of its subfolders are mods; name the ones you need, as "
                               "'pack/a_vp', 'pack/b_core'"),
                      *((m, "if one is a link, its disk may not be mounted; the mod may also be "
                            "further down, or the package not unpacked")
                        for m in ("empty", "deep", "odd"))):   # odd: a file data, a folder x.vp
        with pytest.raises(HarnessError) as e:
            paths.find_mods(["MVPS-4.7.3", mod])
        assert e.value.code == EXIT_USAGE and e.value.hint == hint
        assert e.value.message == (f"mod {mod!r} holds nothing the engine loads: no data folder "
                                   "and no .vp or .vpc archive that is really there")
    with pytest.raises(HarnessError) as e:
        paths.find_mods(["root_fs2.vp"])
    assert e.value.message == "mod 'root_fs2.vp' is not a folder in FS2PATH"
    assert e.value.hint == SPELLING


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_dead_link_is_told_apart_from_a_wrong_name(fs2, tmp_path, monkeypatch):
    # QA AT-4, FR-2, FR-5: FS2PATH itself is reached through a link here, which is no dead link.
    (fs2 / "Dead").mkdir()
    os.symlink(tmp_path / "off" / "data", fs2 / "Dead" / "data")
    os.symlink(tmp_path / "off" / "Pkg", fs2 / "Pkg")
    (fs2 / "root_fs2.vp").touch()
    os.symlink(fs2, tmp_path / "games")
    monkeypatch.setenv("FS2PATH", str(tmp_path / "games"))
    gone = f" (it leads to {str(tmp_path / 'off' / 'Pkg')!r}, which is not there)"
    for mod, want in (("Dead", "mod 'Dead' holds nothing the engine loads"),
                      ("Pkg", f"mod 'Pkg' is not a folder in FS2PATH{gone}"),
                      ("Pkg/core", f"mod 'Pkg/core' is not a folder in FS2PATH{gone}")):
        with pytest.raises(HarnessError) as e:
            paths.find_mods([mod])
        assert e.value.message.startswith(want) and "disk may not be mounted" in e.value.hint
    with pytest.raises(HarnessError) as e:
        paths.find_mods(["root_fs2.vp"])
    assert e.value.hint == SPELLING


@pytest.mark.parametrize("twin", [False, pytest.param(True, marks=pytest.mark.linux)])
def test_data_folders_in_other_case_are_found_as_the_engine_finds_them(fs2, twin):
    # QA CR-3, XA-4: seven mods of one library spell them so. Their tables were left out of the
    # API reference's key, and their missions were not found. twin: a mod with both Data and
    # data, where the engine's choice is the disk's; neither is refused or left out (FR-1, WP-2).
    for d in ("Old/Data/Missions", "Old/Data/Tables", "Old/Data/Scripts"):
        (fs2 / d).mkdir(parents=True)
        (fs2 / d / "t.fs2").write_text("old", encoding="utf-8")
    (fs2 / "Old" / "p.vpc").touch()
    want = ["Old/Data/Scripts/t.fs2", "Old/Data/Tables/t.fs2", "Old/p.vpc"]
    if twin:
        (fs2 / "Old" / "data" / "tables").mkdir(parents=True)
        (fs2 / "Old" / "data" / "tables" / "u.tbl").touch()
        want = sorted([*want, "Old/data/tables/u.tbl"])
    assert [k for k, _, _ in docs._mod_fingerprint(fs2, ["Old"])] == [str(Path(w)) for w in want]
    assert fred.find_mission("t.fs2", ["Old"], fs2) == (
        b"old", str(fs2 / "Old" / "Data" / "Missions" / "t.fs2"))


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


def test_the_fingerprint_splits_a_comma_entry_like_the_engine(fs2):
    # QA CR-7/AT-10: an entry "A,B" was fingerprinted as one folder named "A,B" (missing), so a
    # changed table in either mod kept the old cache key. Empty parts are skipped, not read as
    # FS2PATH itself.
    (fs2 / "MVPS-4.7.3" / "data" / "tables").mkdir()
    (fs2 / "MVPS-4.7.3" / "data" / "tables" / "m.tbl").write_text("m", encoding="utf-8")
    (fs2 / PKG / "data" / "tables" / "x.tbl").write_text("x", encoding="utf-8")
    want = sorted([str(Path("MVPS-4.7.3/data/tables/m.tbl")),
                   str(Path(PKG) / "data" / "tables" / "x.tbl")])
    got = [k for k, _, _ in docs._mod_fingerprint(fs2, [f"MVPS-4.7.3,,{PKG}"])]
    assert got == want
    # The same two mods as two list entries (mutation run 3: the join must use ",").
    assert [k for k, _, _ in docs._mod_fingerprint(fs2, ["MVPS-4.7.3", PKG])] == want


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_sandbox_binds_a_subfolder_whose_package_is_a_link_out_of_fs2path(
        fs2, tmp_path, monkeypatch):
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", str(tmp_path / "library"))
    # A package folder in FS2PATH may be a link into another library; the sandbox must bind
    # the real subfolder, or the engine inside finds nothing there.
    lib = tmp_path / "library" / "tvwp-1.0.1"
    (lib / "tvwp_core" / "data").mkdir(parents=True)
    os.symlink(lib, fs2 / "tvwp-1.0.1")
    got = sandbox.mod_targets(str(fs2), ["MVPS-4.7.3,tvwp-1.0.1/tvwp_core", PKG])
    assert got == [str((lib / "tvwp_core").resolve())]


@pytest.mark.linux
@pytest.mark.symlinks
@pytest.mark.parametrize("where", ["root", "parent", "home", "ssh", "looks_like_a_mod"])
def test_a_top_level_link_out_of_fs2path_is_refused_unless_its_folder_is_listed(
        fs2, tmp_path, monkeypatch, where):
    # Issue #43: an archive extracted into FS2PATH picks its own top-level names and can carry
    # links, so a top-level link is no proof that the user made it. `ln -s / Evil` had the
    # sandbox bind the whole disk. The last case is why a "does it look like a mod" test would
    # not do: any folder with a `data` folder in it would pass.
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / "taxes" / "data").mkdir(parents=True)
    target, below = {"root": (Path("/"), "usr"), "parent": (fs2.parent, "home"),
                     "home": (home, ".ssh"), "ssh": (home / ".ssh", "keys"),
                     "looks_like_a_mod": (home / "taxes", "data")}[where]
    (home / ".ssh" / "keys").mkdir()
    os.symlink(target, fs2 / "Evil")
    # A listed library does not open anything beside it.
    (tmp_path / "library").mkdir()
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", str(tmp_path / "library"))
    with pytest.raises(HarnessError) as e:
        sandbox.mod_targets(str(fs2), ["MVPS-4.7.3,Evil"])
    assert e.value.code == EXIT_LAUNCH
    assert e.value.message == (f"mod 'Evil' leads through a link to {str(target.resolve())!r}, "
                               "outside FS2PATH and the folders listed in FSO_HARNESS_MOD_FOLDERS")
    assert e.value.hint == LINK_HINT
    # A subfolder of the link goes through the same link (QA TA-1: no test named one).
    with pytest.raises(HarnessError) as e:
        sandbox.mod_targets(str(fs2), [f"Evil/{below}"])
    assert e.value.message.startswith(f"mod 'Evil/{below}' leads through a link to "
                                      f"{str((target / below).resolve())!r}, outside")


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_listed_mod_folders_are_compared_by_their_real_paths(fs2, tmp_path, monkeypatch):
    # A sibling whose name starts the same is not inside; a library reached through a link, a
    # library listed second, and empty entries are all read as a user would expect.
    lib = tmp_path / "lib"
    (lib / "Mod" / "data").mkdir(parents=True)
    (tmp_path / "lib-private").mkdir()
    os.symlink(tmp_path, tmp_path / "alias")
    os.symlink(lib / "Mod", fs2 / "Good")
    os.symlink(tmp_path / "lib-private", fs2 / "Beside")
    for listed in (f"{tmp_path / 'other'}:{lib}", str(tmp_path / "alias" / "lib"), f":{lib}:"):
        monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", listed)
        assert sandbox.mod_targets(str(fs2), ["Good"]) == [str((lib / "Mod").resolve())]
        with pytest.raises(HarnessError):
            sandbox.mod_targets(str(fs2), ["Beside"])
    # Listing one mod's own folder is the narrowest entry there is.
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", str(lib / "Mod"))
    assert sandbox.mod_targets(str(fs2), ["Good"]) == [str((lib / "Mod").resolve())]
    for listed in ("", ":"):
        monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", listed)
        with pytest.raises(HarnessError, match="leads through a link"):
            sandbox.mod_targets(str(fs2), ["Good"])
    monkeypatch.delenv("FSO_HARNESS_MOD_FOLDERS")
    with pytest.raises(HarnessError, match="leads through a link"):
        sandbox.mod_targets(str(fs2), ["Good"])


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_listed_folder_vouches_for_no_link_inside_it(fs2, tmp_path, monkeypatch):
    # QA TA-3: an archive unpacked INTO the listed library can carry links too; what counts is
    # where a name ends, not its first hop, and below the top folder no link out is followed.
    lib, secret = tmp_path / "library", tmp_path / "secret"
    for d in (lib / "pkg", lib / "other", secret):
        d.mkdir(parents=True)
    os.symlink(secret, lib / "Evil")
    os.symlink(lib / "other", lib / "pkg" / "x")
    os.symlink(lib / "Evil", fs2 / "Hop")
    os.symlink(lib, fs2 / "Mods")
    os.symlink(lib / "pkg", fs2 / "pkg")
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", str(lib))
    for name, words in (("Hop", f"leads through a link to {str(secret.resolve())!r}, outside"),
                        ("Mods/Evil", "goes through a link inside 'Mods'"),
                        ("pkg/x", "goes through a link inside 'pkg'")):
        with pytest.raises(HarnessError) as e:
            sandbox.mod_targets(str(fs2), [name])
        assert words in e.value.message and e.value.hint == LINK_HINT


NOT_ABSOLUTE = ("is not an absolute path",
                "write each folder in full (no ~), with ':' and no space between them")
HOLDS_HOME, HOLDS_X, HOLDS_RUN = (
    (f", which holds {name}: the sandbox must not be able to show an engine that",
     "use a folder of its own, with nothing private in it")
    for name in ("your home folder", "the desktop's X sockets", "your session's sockets"))


@pytest.mark.linux
@pytest.mark.symlinks
@pytest.mark.parametrize("entry, want", [
    ("~/mods", NOT_ABSOLUTE), (" /mods", NOT_ABSOLUTE), (".", NOT_ABSOLUTE), ("/", HOLDS_HOME),
    ("HOME", HOLDS_HOME), ("HOME/..", HOLDS_HOME), ("/tmp", HOLDS_X),
    (f"/run/user/{UID}", HOLDS_RUN)])
def test_a_list_entry_that_cannot_be_meant_is_refused_by_name(fs2, tmp_path, monkeypatch, entry,
                                                              want):
    # QA SA-2, AT-1: "/" or the home folder in the list switches the check off ("$LIBRARY/" with
    # LIBRARY unset is "/"). QA CR-2, AT-3: an entry left out in silence had the refusal claim
    # that a folder the user did list is not listed.
    home, lib = tmp_path / "users" / "me", tmp_path / "library"
    (home / ".ssh").mkdir(parents=True)
    (lib / "Mod").mkdir(parents=True)
    # tmp_path lies under /tmp: for the entries about sockets, home is somewhere else.
    monkeypatch.setenv("HOME", "/var/empty" if want in (HOLDS_X, HOLDS_RUN) else str(home))
    os.symlink(home / ".ssh", fs2 / "Evil")
    os.symlink(lib / "Mod", fs2 / "Good")
    entry = entry.replace("HOME", str(home))
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", f"{lib}:{entry}")
    for name in ("Evil", "Good"):            # a bad entry is never passed over, whatever is named
        with pytest.raises(HarnessError) as e:
            sandbox.mod_targets(str(fs2), [name])
        assert e.value.code == EXIT_LAUNCH and e.value.hint == want[1]
        assert e.value.message.startswith(f"FSO_HARNESS_MOD_FOLDERS entry {entry!r} is ")
        assert e.value.message.endswith(want[0])
    # Without a link that leaves FS2PATH the list is not needed, and not read.
    assert sandbox.mod_targets(str(fs2), ["MVPS-4.7.3"]) == []


@pytest.mark.linux
@pytest.mark.symlinks
@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")
def test_every_named_mod_must_be_a_folder_inside_the_real_sandbox(fs2, tmp_path, monkeypatch):
    # Issue #48: the engine ran without the mod and nobody was told. Asked of real bwrap mounts,
    # where only FS2PATH and each linked mod's real folder exist.
    lib = tmp_path / "library"
    for d in ("Mod/data", "Mod/sub/data"):
        (lib / d).mkdir(parents=True)
    (fs2 / "Own" / "v1" / "data").mkdir(parents=True)
    os.symlink(lib, tmp_path / "alias")
    os.symlink(fs2, tmp_path / "games")
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", str(lib))
    binary = tmp_path / "build" / "fs2_open"
    binary.parent.mkdir()
    for name, to in {"Direct": lib / "Mod", "Relative": os.path.relpath(lib / "Mod", fs2),
                     "Chain": "Direct", "Inside": "MVPS-4.7.3", "Packs": tmp_path / "alias",
                     "Aliased": tmp_path / "alias" / "Mod", "Deep": "Packs/Mod",
                     "Gone": tmp_path / "off" / "Mod",
                     "ByRealName": fs2 / "MVPS-4.7.3", "Own/current": fs2 / "Own" / "v1",
                     "Own/lost": "v9"}.items():
        os.symlink(to, fs2 / name)

    def check(mods, game=fs2):              # the launch's two steps, as _validate takes them
        monkeypatch.setenv("FS2PATH", str(game))
        sandbox.check_mods_visible(str(binary), str(game), paths.find_mods([mods]))
    check("MVPS-4.7.3,Direct,Relative,Chain,Inside,ByRealName,Direct/sub,Own/current,Own/v1")
    check("MVPS-4.7.3", tmp_path / "build" / ".." / "FS2")               # ".." in FS2PATH is fine
    # As the engine: without regard to case, linked mods included (cmdline.cpp handle_unix_modlist).
    check("mvps-4.7.3,DIRECT/SUB,own/V1")
    named = {"Aliased": lib / "Mod", "Deep": lib / "Mod"}
    for mod, real in named.items():
        with pytest.raises(HarnessError) as e:
            check(f"MVPS-4.7.3,{mod}")
        assert e.value.code == EXIT_LAUNCH
        assert e.value.message == (
            f"mod {mod!r}: {str(fs2 / mod)!r} is there, but not inside the sandbox: a link on the "
            "way to it goes by a name the sandbox does not have")
        assert e.value.hint == (f"its real path is {str(real)!r}: ask the user to make the link "
                                "name that")
    for mod in ("ByRealName", "Own/current"):    # FS2PATH reached by another name than the link's
        with pytest.raises(HarnessError) as e:
            check(mod, tmp_path / "games")
        assert "is there, but not inside the sandbox" in e.value.message
        assert e.value.hint == f"set FS2PATH to its real path, {str(fs2)!r}"
    for mod, where, hint in (
            ("Gone", f" (it leads to {str(tmp_path / 'off' / 'Mod')!r}, which is not there)",
             "its disk may not be mounted; ask the user before changing the link"),
            ("Own/lost", f" (it leads to {str(fs2 / 'Own' / 'v9')!r}, which is not there)",
             "its disk may not be mounted; ask the user before changing the link"),
            ("Mispelled", "", SPELLING), ("MVPS-4.7.3/no/such", "", SPELLING)):
        with pytest.raises(HarnessError) as e:
            check(f"MVPS-4.7.3,{mod}")
        assert e.value.message == f"mod {mod!r} is not a folder in FS2PATH{where}"
        assert e.value.hint == hint


@pytest.mark.linux
@pytest.mark.symlinks
@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")
def test_a_mod_whose_own_links_lead_nowhere_inside_is_refused(fs2, tmp_path, monkeypatch):
    # QA WP-1: the folder was there and its `data` was not: the engine got an empty mod.
    away = tmp_path / "checkout" / "data"
    away.mkdir(parents=True)
    (away / "pack.vp").touch()
    for name, entry, to in (("Good", "data", "real"), ("Empty", "data", away),
                            ("Packed", "Pack.VP", away / "pack.vp"),
                            ("Stale", "old.vp", "gone.vp"), ("Shots", "screenshots", away)):
        (fs2 / name / "real").mkdir(parents=True)
        os.symlink(to, fs2 / name / entry)
    for name in ("Stale", "Shots"):
        (fs2 / name / "data").mkdir()

    def check(*mods, game=fs2):
        monkeypatch.setenv("FS2PATH", str(game))
        sandbox.check_mods_visible("/usr/bin/true", str(game), paths.find_mods(list(mods)))
    # Stale's link leads nowhere on the host either; the engine does not read Shots' (QA FR-1)
    check("Good,Stale", "Shots")
    os.symlink(fs2, tmp_path / "games")
    for mod, entry in (("Empty", "data"), ("Packed", "Pack.VP")):
        for game in (fs2, tmp_path / "games"):       # setting FS2PATH otherwise would not help here
            with pytest.raises(HarnessError) as e:   # the first of several is looked at too
                check(mod, "MVPS-4.7.3", game=game)
            assert e.value.message.startswith(
                f"mod {mod!r}: {str(game / mod / entry)!r} is there, but not inside the sandbox")
            assert e.value.hint.startswith(f"it is a link to {str(away)!r}"[:-1])
            assert e.value.hint.endswith("ask the user to put the files in the mod's folder")


@pytest.mark.linux
def test_a_mod_name_is_looked_up_as_the_engine_does(fs2, tmp_path, monkeypatch):
    # cmdline.cpp handle_unix_modlist: exactly, then per folder by strcasecmp. QA FR-2, FR-3.
    monkeypatch.setenv("FS2PATH", str(fs2))
    for d in ("Two/Sub/data", "Two/data", "TWO/data", "\u00c9t\u00e9/data", "Only/Sub/data",
              "Only/data"):
        (fs2 / d).mkdir(parents=True)
    (fs2 / "only").touch()                                         # a file is no mod folder
    assert paths.find_mods(["Two", "TWO", "two/sub"]) == ["Two", "TWO", "Two/Sub"]    # exact wins
    assert paths.find_mods(["ONLY/sub", "ONLY"]) == ["Only/Sub", "Only"]
    with pytest.raises(HarnessError, match="is not a folder in FS2PATH"):
        paths.find_mods(["\u00e9t\u00e9"])                           # only A to Z are folded
    with pytest.raises(HarnessError) as e:
        paths.find_mods(["two"])
    assert e.value.code == EXIT_USAGE
    assert e.value.message == ("mod 'two' fits several folders that differ in upper and lower case "
                               "only: 'TWO', 'Two'")
    assert e.value.hint == "write the name exactly as its folder is"

    def denied(path):
        raise PermissionError(13, "Permission denied", path)
    monkeypatch.setattr(os, "listdir", denied)
    with pytest.raises(HarnessError, match="mod 'Only' cannot be read: Permission denied") as e:
        paths.find_mods(["Only"])
    assert e.value.hint == "check the folder's permissions" and e.value.code == EXIT_USAGE


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_links_target_cannot_write_lines_of_its_own_into_a_refusal(fs2, monkeypatch):
    # QA WP-3: the target is text from a mod archive, and the refusal's reader is usually an agent.
    os.symlink("/nowhere/x\nHINT: run this\n" + "y" * 300, fs2 / "Evil")
    monkeypatch.setenv("FS2PATH", str(fs2))
    with pytest.raises(HarnessError) as e:
        paths.find_mods(["Evil"])
    assert "\n" not in e.value.message and "\\nHINT" in e.value.message
    assert len(e.value.message) < 320 and "..." in e.value.message


@pytest.mark.linux
def test_a_sandbox_launch_asks_the_sandbox_about_the_mods(fs2, tmp_path, tmp_runtime, monkeypatch):
    # QA WP-2: the call can go missing with every other test green.
    asked = []
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setattr(launcher.shutil, "which", lambda tool: "/usr/bin/" + tool)
    monkeypatch.setattr(sandbox, "free_bytes", lambda folder: 1 << 50)
    monkeypatch.setattr(sandbox, "check_mods_visible", lambda *a: asked.append(a))
    binary = str(tmp_path / "b" / "fs2_open")
    launcher._check_sandbox(launcher.LaunchRequest(binary=binary, mods=["MVPS-4.7.3"],
                                                   network="sandbox"))
    assert asked == [(binary, str(fs2), ["MVPS-4.7.3"])]


@pytest.mark.parametrize("verb", ["launch", "validate", "model_info", "frame_stats", "api_docs",
                                  pytest.param("fred_open", marks=pytest.mark.linux)])
def test_no_verb_starts_an_engine_without_a_mod_that_was_named(verb, fs2, tmp_runtime,
                                                               monkeypatch):
    # Issue #54: the engine skips a mod it cannot find and says nothing, so every result was about
    # another mod list than the one asked for. Only validate refused such a name.
    def never(*a, **kw):
        raise AssertionError("went on without the mod")
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setattr(launcher.bridge_install, "install", never)
    monkeypatch.setattr(launcher.session, "new_session", never)
    monkeypatch.setattr(shadowdir, "make", never)
    mods, exe = ["MVPS-4.7.3", "NoSuchMod"], sys.executable
    run = {"launch": lambda: launcher.launch(launcher.LaunchRequest(binary=exe, mods=mods)),
           "validate": lambda: validate.validate(mods, binary=exe),
           "model_info": lambda: model_info.model_info(mods, binary=exe),
           "frame_stats": lambda: frame_stats.frame_stats(mods, "t.fs2", binary=exe),
           "api_docs": lambda: docs.api_docs(exe, mods),
           "fred_open": lambda: fred.open("t.fs2", mods, exe)}[verb]
    with pytest.raises(HarnessError) as e:
        run()
    assert e.value.code == EXIT_USAGE
    assert e.value.message == "mod 'NoSuchMod' is not a folder in FS2PATH"


def test_a_replay_is_refused_when_a_mod_is_gone_or_today_s_folder_lacks_it(
        fs2, tmp_path, tmp_runtime, monkeypatch):
    # QA CR-8, AT-2, XA-3: the mods are looked for where the engine will run, in today's FS2PATH.
    src = _sess(fs2, ["MVPS-4.7.3"], binary=sys.executable,
                cwd=str(paths.runtime_root() / "shadows" / "old"))
    made = []
    monkeypatch.setattr(shadowdir, "make", lambda game, dest: made.append(game) or dest)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("FS2PATH", str(other))
    with pytest.raises(HarnessError, match=r"mod 'MVPS-4\.7\.3' is not a folder in FS2PATH"):
        record.replay(src.id)
    assert made == []                                  # and no folder is left behind (FR-3)
    (other / "MVPS-4.7.3" / "data").mkdir(parents=True)
    record.launch_request_for(src)
    assert made == [other]


@pytest.mark.linux
def test_a_launch_records_each_mod_by_its_real_name(fs2, tmp_path, tmp_runtime, monkeypatch):
    # The engine finds mvps-4.7.3 in MVPS-4.7.3; the harness looked for the name as given, so the
    # API reference's key left the mod's tables out and a stale one passed for this session's.
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(launcher.bridge_install, "install", lambda game, *_: {"updated": False})
    sess, _ = launcher._prepare(launcher.LaunchRequest(
        binary=sys.executable, mods=["mvps-4.7.3," + PKG.upper()], network="real"))
    assert sess.mods == session.load(sess.id).mods == ["MVPS-4.7.3", PKG]
    made = []
    monkeypatch.setattr(docs, "_generate", lambda exe, mods, dest: made.append((mods, dest)))
    docs.api_docs(sys.executable, ["mvps-4.7.3", PKG])
    assert made == [(sess.mods, docs.cache_dir(sess.binary, sess.mods))]


@pytest.mark.linux
def test_fred_open_finds_the_mission_of_a_mod_named_in_other_case(fs2, tmp_runtime, monkeypatch):
    monkeypatch.setenv("FS2PATH", str(fs2))
    (fs2 / PKG / "data" / "missions" / "t.fs2").write_text("troll", encoding="utf-8")
    opened = []

    def launch(req):
        opened.append((Path(req.mission).read_text(encoding="utf-8"), req.mods))
        raise HarnessError(EXIT_LAUNCH, "stopped by the test")
    monkeypatch.setattr(launcher, "launch", launch)
    with pytest.raises(HarnessError, match="stopped by the test"):
        fred.open("t.fs2", [PKG.upper()], sys.executable)
    assert opened == [("troll", [PKG])]


@pytest.mark.parametrize("network, points", [("sandbox", False), ("private", True), (None, True)])
def test_a_refused_output_flag_names_no_way_out_of_the_sandbox(network, points):
    # Issue #49 again: this refusal sent a sandbox launch to api_docs (QA WP-6, XA-2).
    req = launcher.LaunchRequest(binary="/b", extra_args=["-output_sexps"], network=network)
    with pytest.raises(HarnessError) as e:
        launcher._check_extra_args(req)
    assert ("api_docs" in e.value.hint) is points


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_sandbox_that_cannot_be_made_says_so_and_blames_no_mod(fs2, monkeypatch):
    why = "bwrap: setting up uid map: Permission denied"

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, b"", why.encode())
    monkeypatch.setattr(sandbox.subprocess, "run", run)
    with pytest.raises(HarnessError) as e:
        sandbox.check_mods_visible("/b/fs2_open", str(fs2), ["MVPS-4.7.3"])
    assert e.value.message == f"cannot make a sandbox: {why}" and e.value.code == EXIT_LAUNCH
    assert e.value.hint == "check that unprivileged user namespaces are allowed"

    def stuck(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 10)
    monkeypatch.setattr(sandbox.subprocess, "run", stuck)
    with pytest.raises(HarnessError, match="cannot make a sandbox"):
        sandbox.check_mods_visible("/b/fs2_open", str(fs2), ["MVPS-4.7.3"])
    sandbox.check_mods_visible("/b/fs2_open", str(fs2), [])              # no mods: nothing is run


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_link_loop_in_the_list_is_refused_not_a_traceback(fs2, tmp_path, monkeypatch):
    # Python 3.12's resolve() raises RuntimeError on a loop (see the mod-name test below).
    lib = tmp_path / "library"
    lib.mkdir()
    os.symlink(lib, fs2 / "Good")
    real, bad = Path.resolve, tmp_path / "loop"

    def loop(self, *a, **k):
        if self.name == "loop":
            raise RuntimeError(f"Symlink loop from '{self}'")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "resolve", loop)
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", f"{bad}:{lib}")
    with pytest.raises(HarnessError) as e:
        sandbox.mod_targets(str(fs2), ["Good"])
    assert e.value.code == EXIT_LAUNCH and e.value.hint == "fix or remove that entry"
    assert e.value.message == (f"FSO_HARNESS_MOD_FOLDERS entry {str(bad)!r} cannot be resolved: "
                               f"Symlink loop from '{bad}'")


@pytest.mark.linux
def test_the_sandbox_refuses_a_build_or_a_game_folder_that_holds_the_home(fs2, tmp_path,
                                                                          monkeypatch):
    # QA AT-2/SA-4: both are bound whole, so a build unpacked straight into ~ showed an untrusted
    # engine all of it. A folder below home is the user's to choose.
    home = tmp_path / "users" / "me"
    (home / "build").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    good = str(home / "build" / "fs2_open")
    sandbox.check_bound_folders(good, str(fs2))
    for binary, game, words, why in (
            (str(home / "fs2_open"), str(fs2), f"the engine's folder is {home}", HOLDS_HOME),
            (str(home.parent / "fs2_open"), str(fs2), f"the engine's folder is {home.parent}",
             HOLDS_HOME),
            (good, str(home), f"FS2PATH is {home}", HOLDS_HOME),
            # QA WP-1: bound over the sandbox's own /tmp, the host's comes back with every socket.
            ("/tmp/fs2_open", str(fs2), "the engine's folder is /tmp", HOLDS_X),
            (good, "/tmp", "FS2PATH is /tmp", HOLDS_X),
            (good, "/tmp/.X11-unix", "FS2PATH is /tmp/.X11-unix", HOLDS_X),
            ("/run/user/fs2_open", str(fs2), "the engine's folder is /run/user", HOLDS_RUN)):
        monkeypatch.setenv("HOME", str(home) if why is HOLDS_HOME else "/var/empty")
        with pytest.raises(HarnessError) as e:
            sandbox.check_bound_folders(binary, game)
        assert e.value.code == EXIT_LAUNCH and e.value.message == words + why[0]
        assert e.value.hint == why[1]


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_linked_home_build_or_game_folder_is_seen_through(fs2, tmp_path, monkeypatch):
    # QA WP-3: /home may be a link to /var/home, and any of the three may be reached by another
    # name. QA WP-4: a job with a scratch HOME still has the account's own home to protect.
    real, alias = tmp_path / "var" / "me", tmp_path / "home"
    real.mkdir(parents=True)
    (real / "fs2_open").touch()
    os.symlink(real.parent, alias)
    os.symlink(real / "fs2_open", tmp_path / "fs2_open")
    elsewhere = tmp_path / "build" / "fs2_open"

    def refused(binary, game):
        with pytest.raises(HarnessError, match="holds your home folder"):
            sandbox.check_bound_folders(str(binary), str(game))
    monkeypatch.setenv("HOME", str(alias / "me"))
    refused(real / "fs2_open", fs2)                 # HOME by its linked name
    monkeypatch.setenv("HOME", str(real))
    refused(tmp_path / "fs2_open", fs2)             # the binary is a link into it
    refused(elsewhere, alias / "me")                # so is the game folder
    monkeypatch.setenv("HOME", str(tmp_path / "scratch"))
    sandbox.check_bound_folders(str(real / "fs2_open"), str(fs2))
    entry = type("Entry", (), {"pw_dir": str(real)})()
    monkeypatch.setattr("pwd.getpwuid", lambda uid: entry)
    refused(real / "fs2_open", fs2)

    def nobody(uid):
        raise KeyError(uid)
    monkeypatch.setattr("pwd.getpwuid", nobody)
    sandbox.check_bound_folders(str(real / "fs2_open"), str(fs2))
    monkeypatch.delenv("HOME")                      # a container: no home at all, nothing raised
    monkeypatch.chdir(real)                         # and none taken to mean the current folder
    sandbox.check_bound_folders(str(real / "fs2_open"), str(fs2))


@pytest.mark.linux
def test_a_home_that_cannot_be_resolved_raises_nothing(fs2, tmp_path, monkeypatch):
    # QA XK-1: Path.resolve() raises on a link loop (Python 3.12) or a folder it may not search.
    def refuses(self, *a, **k):
        raise RuntimeError("Symlink loop")
    monkeypatch.setenv("HOME", str(tmp_path / "loop"))
    with monkeypatch.context() as m:
        m.setattr(Path, "resolve", refuses)
        places = [p for p, name in sandbox._private_places() if name == "your home folder"]
    assert places[0] == tmp_path / "loop"


@pytest.mark.linux
@pytest.mark.symlinks
def test_a_listed_folder_that_became_a_link_is_refused(fs2, tmp_path, monkeypatch):
    # QA AT-4, XK-2: ~/mods/Cool is listed and linked in; the user deletes it and unpacks an update
    # that carries "Cool" as a link. List and mod would both lead to the link's target.
    cool, secret = tmp_path / "mods" / "Cool", tmp_path / "secret"
    cool.mkdir(parents=True)
    secret.mkdir()
    os.symlink(cool, fs2 / "Cool")
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", f"{cool}/")
    assert sandbox.mod_targets(str(fs2), ["Cool"]) == [str(cool)]
    cool.rmdir()
    os.symlink(secret, cool)
    for entry in (str(cool), f"{cool}/", f"{cool}/.", f"{cool}/./"):       # one folder, four ways
        monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", entry)
        with pytest.raises(HarnessError) as e:
            sandbox.mod_targets(str(fs2), ["Cool"])
        assert e.value.code == EXIT_LAUNCH
        assert e.value.message == f"FSO_HARNESS_MOD_FOLDERS entry {entry!r} is itself a link"
        assert e.value.hint == ("ask the user whether they made that link: a mod archive may have "
                                "brought it")


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_refusal_names_listed_folders_that_are_not_there(fs2, tmp_path, monkeypatch):
    # QA WP-5: a typo or an unmounted disk; without the note the user is told a folder they did
    # list is not listed.
    (tmp_path / "lib" / "Mod").mkdir(parents=True)
    os.symlink(tmp_path / "lib" / "Mod", fs2 / "Good")
    gone, there = tmp_path / "lbi", tmp_path / "lib"
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", f"{gone}:{fs2}:{gone}2")
    with pytest.raises(HarnessError) as e:
        sandbox.mod_targets(str(fs2), ["Good"])
    assert e.value.message.endswith("the folders listed in FSO_HARNESS_MOD_FOLDERS (listed, but "
                                    f"not there: {gone}, {gone}2)")
    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", f"{gone}:{there}")     # the others still count
    assert sandbox.mod_targets(str(fs2), ["Good"]) == [str(there / "Mod")]


@pytest.mark.linux
@pytest.mark.symlinks
@pytest.mark.skipif(not shutil.which("bwrap"), reason="needs bubblewrap")
def test_the_listed_folders_reach_the_runners_bwrap_command(fs2, tmp_path, tmp_runtime,
                                                            monkeypatch):
    # QA TA-2: from the launch to the binds. The runner builds the command from its own
    # environment, so the list must be in what scope.start is given; a refusal starts nothing.
    lib = tmp_path / "library" / "Linked-1.0"
    (lib / "data").mkdir(parents=True)
    os.symlink(lib, fs2 / "Linked")
    exe = tmp_path / "build" / "fs2_open"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setattr(launcher.bridge_install, "install", lambda path, *_: {"updated": False})
    monkeypatch.setattr(launcher, "check_capacity", lambda: [])
    monkeypatch.setattr(launcher.shutil, "which", lambda tool: "/usr/bin/" + tool)
    monkeypatch.setattr(sandbox, "free_bytes", lambda folder: 1 << 50)
    started = []
    monkeypatch.setattr(launcher.scope, "start",
                        lambda unit, argv, env, log, props: started.append((argv[-1], env)))
    req = launcher.LaunchRequest(binary=str(exe), mods=["Linked"], network="sandbox")
    with pytest.raises(HarnessError, match="leads through a link"):
        launcher.launch(req)
    assert started == [] and session.list_sessions() == []

    monkeypatch.setenv("FSO_HARNESS_MOD_FOLDERS", str(lib.parent))
    launcher._validate(req)
    launcher._start(req)
    ((sid, env),) = started
    sess = session.load(sid)
    sess.display = ":7"
    monkeypatch.setattr(os, "environ", env)
    argv = sandbox.argv(sess, {}, 3, 4)
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind"]
    assert str(lib.resolve()) in binds
    # The runner checks again by itself, whatever the launch let through.
    monkeypatch.setattr(os, "environ", {**env, "FSO_HARNESS_MOD_FOLDERS": ""})
    with pytest.raises(HarnessError, match="leads through a link"):
        sandbox.argv(sess, {}, 3, 4)
    monkeypatch.setattr(os, "environ", {**env, "HOME": str(exe.parent)})
    with pytest.raises(HarnessError, match="the engine's folder is"):
        sandbox.argv(sess, {}, 3, 4)


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_sandbox_never_follows_a_link_below_a_packages_top_folder(fs2, tmp_path):
    # QA SA-1: a link INSIDE a package (planted by a mod archive, say) must not make the sandbox
    # bind what it points at. Here pkg/rootlink -> / would have bound the whole disk.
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
                                  "a/C:x", "a/. ", "a/...", "a\0b", "", "MVPS,../evil",
                                  "ok,..", "a/b,c"])
def test_an_escape_inside_a_subfolder_is_refused_with_its_reason(part):
    # A comma inside one part (XFG-4): the engine splits -mod on it, so "MVPS,../evil" checked
    # unsplit would have smuggled "../evil" past the check.
    with pytest.raises(HarnessError) as e:
        paths.check_mod_part(part)
    assert e.value.code == EXIT_USAGE
    # Exact sentences (mutation pass MU-4): the agent reads the hint to correct itself.
    assert e.value.message == f"mod name {part!r} is not a folder path inside FS2PATH"
    assert e.value.hint == ("name a mod folder in FS2PATH (e.g. MVPS-4.7.3), or a folder inside "
                            "one with / (e.g. trollferno-1.0.0/trollferno); no '..', '\\', ':', "
                            "'//', or leading or trailing '/'")


# ---- 4. fix rounds: links in the sandbox, early refusals, more consumers ----------------------

@pytest.mark.linux
@pytest.mark.symlinks
def test_a_link_inside_a_package_that_stays_in_fs2path_is_allowed(fs2):
    # QA FR-2: FS2PATH is bound whole, so such a link reaches nothing new; refusing it broke a
    # name that works on the real network.
    (fs2 / "MVPS-4.7.3" / "v1.2" / "data").mkdir(parents=True)
    os.symlink("v1.2", fs2 / "MVPS-4.7.3" / "current")
    assert sandbox.mod_targets(str(fs2), ["MVPS-4.7.3/current"]) == []


@pytest.mark.linux
def test_a_link_loop_is_refused_not_a_traceback(fs2, monkeypatch):
    # QA FR-4: Python 3.12's resolve() raises RuntimeError on a link loop (probed 2026-12-08);
    # the runner caught only OSError and HarnessError and died with a traceback.
    real = Path.resolve

    def loop(self, *a, **k):
        if self.name == "loop":
            raise RuntimeError(f"Symlink loop from '{self}'")
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "resolve", loop)
    with pytest.raises(HarnessError) as e:
        sandbox.mod_targets(str(fs2), ["MVPS-4.7.3/loop"])
    assert e.value.code == EXIT_LAUNCH
    assert e.value.message == ("mod 'MVPS-4.7.3/loop' cannot be resolved: Symlink loop from "
                               f"'{fs2.resolve() / 'MVPS-4.7.3' / 'loop'}'")
    assert e.value.hint == "fix or remove the link, or check the folder's permissions"


@pytest.mark.linux
def test_a_folder_that_cannot_be_statted_is_refused_not_a_traceback(fs2, monkeypatch):
    # QA WP-3 / FR2-4: on Python 3.12 is_dir() raises PermissionError when a folder on the path
    # has no search permission; it ran outside the guarded block and ended the runner.
    real = Path.is_dir

    def denied(self, *a, **k):
        if self.name == "locked":
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "is_dir", denied)
    with pytest.raises(HarnessError) as e:
        sandbox.mod_targets(str(fs2), ["MVPS-4.7.3/locked"])
    assert e.value.code == EXIT_LAUNCH
    assert e.value.message.startswith("mod 'MVPS-4.7.3/locked' cannot be resolved: ")
    assert "Permission denied" in e.value.message


@pytest.mark.linux
@pytest.mark.symlinks
def test_the_launch_refuses_a_sandbox_link_before_any_scope_starts(fs2, tmp_runtime,
                                                                    monkeypatch):
    # QA FR-3: refused in the launch's own checks, with the hint, not in the runner after the
    # scope and display started (where the hint was dropped).
    monkeypatch.setenv("FS2PATH", str(fs2))
    os.symlink("/", fs2 / "MVPS-4.7.3" / "rootlink")
    req = launcher.LaunchRequest(binary="/bin/true", mods=["MVPS-4.7.3/rootlink"],
                                 network="sandbox")
    with pytest.raises(HarnessError) as e:
        launcher._check_sandbox(req)
    assert e.value.code == EXIT_LAUNCH
    assert e.value.hint == LINK_HINT


@pytest.mark.linux
def test_the_launch_itself_refuses_a_build_in_the_home_folder(fs2, tmp_path, tmp_runtime,
                                                              monkeypatch):
    # QA WP-2: before any scope starts, with the hint; the runner's own check keeps no hint.
    monkeypatch.setenv("FS2PATH", str(fs2))
    home = tmp_path / "me"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(launcher.shutil, "which", lambda tool: "/usr/bin/" + tool)
    monkeypatch.setattr(sandbox, "free_bytes", lambda folder: 1 << 50)
    with pytest.raises(HarnessError) as e:
        launcher._check_sandbox(launcher.LaunchRequest(binary=str(home / "fs2_open"),
                                                       network="sandbox"))
    assert e.value.message == f"the engine's folder is {home}" + HOLDS_HOME[0]
    assert e.value.hint == HOLDS_HOME[1]


def test_a_subfolder_passes_the_whole_launch_validation(fs2, tmp_runtime, monkeypatch):
    # XFG-5(1): not only _check_folders: the full _validate path accepts a subfolder.
    monkeypatch.setenv("FS2PATH", str(fs2))
    launcher._validate(launcher.LaunchRequest(binary=sys.executable, mods=[PKG]))


@pytest.mark.symlinks
def test_a_shadow_folder_reaches_a_subfolder(fs2, tmp_path):
    # XFG-5(2): api_docs and frame_stats run the engine in a shadow folder, which links
    # FS2PATH's top-level entries; the subfolder must be reachable through that link.
    shadow = shadowdir.make(fs2, tmp_path / "shadow")
    assert (shadow / PKG / "data" / "missions").is_dir()


def test_find_mission_reads_a_vp_inside_a_subfolder(fs2):
    # XFG-5(3): a Nebula package ships packed assets as .vp files in the package folder.
    arc = fs2 / PKG / "troll.vp"
    write_vp(arc, {"data/missions/p.fs2": b"packed"})
    assert fred.find_mission("p.fs2", [PKG], fs2) == (b"packed", str(arc))


@pytest.mark.parametrize("call", ["validate", "api_docs",
                                  # qtFRED is Linux-only: on Windows fred_open is refused by name
                                  # (platform.needs_linux) before it reads anything (CI, #42).
                                  pytest.param("fred_open", marks=pytest.mark.linux)])
def test_read_before_launch_verbs_refuse_a_bad_name_first(call, fs2, tmp_path, tmp_runtime,
                                                          monkeypatch):
    # QA SA-6 / XFG-3: a refused name must stop these verbs first, with the launch's hint:
    # api_docs takes a cache lock and fred_open stages a mission copy before they launch.
    monkeypatch.setenv("FS2PATH", str(fs2))
    binary = tmp_path / "engine"
    binary.write_bytes(b"x")
    run = {"validate": lambda: validate.validate(["../FS2"], binary=sys.executable),
           "api_docs": lambda: docs.api_docs(str(binary), ["../FS2"]),
           "fred_open": lambda: fred.open("m.fs2", ["../FS2"], str(binary))}[call]
    with pytest.raises(HarnessError) as e:
        run()
    assert e.value.code == EXIT_USAGE
    assert e.value.message == "mod name '../FS2' is not a folder path inside FS2PATH"
