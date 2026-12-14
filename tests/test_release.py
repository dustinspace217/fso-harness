"""Unpacked releases (fsoctl/release.py, issue #17): the harness starts the engine an AppRun names,
with the library folder it sets, and every part that asks "which engine" gets that engine."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fsoctl import crash, docs, features, launcher, release, session, sound
from fsoctl.launcher import LaunchRequest

pytestmark = pytest.mark.linux                 # AppRun is a Linux release's script

# The two scripts as FSO ships them (release 26.2.0; qtFRED from the 2026-10-13 nightly).
GAME = ('#!/bin/sh\nHERE=$(dirname $(readlink -f "${0}"))\n'
        'export LD_LIBRARY_PATH="${HERE}"/lib:"$LD_LIBRARY_PATH"\n'
        'exec "${HERE}"/bin/fs2_open_26_2_0_x64_SSE2 $@\n')
QTFRED = ('#!/bin/bash\nHERE=$(dirname $(readlink -f "${0}"))\n'
          'export LD_LIBRARY_PATH=${HERE}/lib:$LD_LIBRARY_PATH\n\n'
          'exec "${HERE}/bin/qtfred_26_1_0_20261013_b37cfda56_x64_SSE2-FASTDBG" "$@"\n')
# Stands in for the engine: says what it was started with.
TELL = ("import json, os, sys; print(json.dumps([sys.argv[1:], os.environ.get('LD_LIBRARY_PATH'), "
        "os.getpid()]))")


def make(root: Path, script: str = GAME, name: str = "fs2_open_26_2_0_x64_SSE2") -> str:
    """Lay out an unpacked release under `root`; return its AppRun's path."""
    (root / "bin").mkdir(parents=True)
    (root / "lib").mkdir()
    engine = root / "bin" / name
    engine.write_text(f"#!{sys.executable}\n{TELL}\n", encoding="utf-8")
    (root / "AppRun").write_text(script, encoding="utf-8")
    for f in (engine, root / "AppRun"):
        f.chmod(0o755)
    return str(root / "AppRun")


def _sess(binary, kind="game", mods=("My Mod",), **kw):
    """A session record for `binary` as _prepare fills it in."""
    engine, lib_dir = release.engine_of(binary) or (None, None)
    return session.new_session(kind=kind, binary=binary, engine=engine, lib_dir=lib_dir,
                               fs2path="/g", mods=list(mods), mission=None, renderer="opengl",
                               width=640, height=480, switches={}, allow_eval=False,
                               extra_args=[], **kw)


@pytest.mark.parametrize("script, name", [
    (GAME, "fs2_open_26_2_0_x64_SSE2"),
    (QTFRED, "qtfred_26_1_0_20261013_b37cfda56_x64_SSE2-FASTDBG")])
def test_both_shipped_scripts_are_read(tmp_path, script, name):
    root = tmp_path / "a folder" / "squashfs-root"           # a space is fine: no shell reads it
    binary = make(root, script, name)
    want = (str(root / "bin" / name), str(root / "lib"))
    assert release.engine_of(binary) == want
    os.symlink(binary, tmp_path / "fso")                     # the script follows its own links
    assert release.engine_of(str(tmp_path / "fso")) == want


@pytest.mark.parametrize("script", [
    GAME.replace("exec ", "export FOO=1\nexec "),            # does one thing more
    GAME.replace('export LD_LIBRARY_PATH="${HERE}"/lib:"$LD_LIBRARY_PATH"\n', ""),   # one less
    GAME.replace("exec ", "exec gdb --args "),
    GAME.replace("$@", "-nosound $@"),
    GAME.replace("bin/fs2_open_26_2_0_x64_SSE2", "bin/../../evil/fs2_open_x"),
    GAME + "#" * release._READ_MAX + "\necho more\n",          # the part not read counts too
    "#!/bin/sh\n\xff\xfe payload\n",
])
def test_any_other_script_is_left_alone(tmp_path, script):
    binary = make(tmp_path / "r", script)
    assert release.engine_of(binary) is None
    assert launcher.engine_command(_sess(binary)) == [binary]


def test_no_release_where_there_is_none(tmp_path):
    binary = make(tmp_path / "r")
    engine = tmp_path / "r" / "bin" / "fs2_open_26_2_0_x64_SSE2"
    assert release.engine_of(str(engine)) is None            # the engine itself: nothing to add
    engine.unlink()
    assert release.engine_of(binary) is None                 # a script naming an engine not there
    assert release.engine_of(str(tmp_path / "nothing")) is None
    # env would read "x=y/..." as one more variable, so such a path keeps its script
    assert release.engine_of(make(tmp_path / "x=y")) is None


@pytest.mark.parametrize("kept", [None, "/my/libs"])
def test_the_engine_gets_what_the_script_would_give_it(tmp_path, tmp_runtime, monkeypatch, kept):
    # The script and the harness side by side. They differ in two ways, both meant: the script
    # leaves an empty entry (the current folder) when the caller had no LD_LIBRARY_PATH, and the
    # game's script takes an argument with a space apart.
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    if kept:
        monkeypatch.setenv("LD_LIBRARY_PATH", kept)
    binary = make(tmp_path / "r")

    def told(argv):
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
        args, libs, pid = json.loads(p.communicate(timeout=20)[0])
        assert pid == p.pid                                  # crash_report and stop go by this pid
        return args, libs
    args, libs = told(launcher.build_argv(_sess(binary)))
    by_script, script_libs = told([binary, *args])
    assert libs == ":".join(p for p in (str(tmp_path / "r" / "lib"), kept) if p)
    assert script_libs == f"{tmp_path / 'r' / 'lib'}:{kept or ''}"
    assert args[1].endswith(",My Mod") and " ".join(args).split() == by_script


def test_a_sandboxed_engine_gets_no_library_folder_of_the_caller(tmp_path, tmp_runtime,
                                                                 monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/my/libs")
    sess = _sess(make(tmp_path / "r"), network="sandbox")
    assert launcher.engine_command(sess)[:2] == ["/usr/bin/env",
                                                 f"LD_LIBRARY_PATH={tmp_path / 'r' / 'lib'}"]


def test_qtfred_starts_the_same_way(tmp_path, tmp_runtime, monkeypatch):
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    name = "qtfred_26_1_0_20261013_b37cfda56_x64_SSE2-FASTDBG"
    sess = _sess(make(tmp_path / "r", QTFRED, name), kind="qtfred")
    assert launcher.build_argv(sess)[:5] == ["/usr/bin/env", f"LD_LIBRARY_PATH={sess.lib_dir}",
                                             str(tmp_path / "r" / "bin" / name), "-mod", "My Mod"]


def test_the_launch_records_the_engine_and_still_the_path_it_was_given(tmp_path, tmp_runtime,
                                                                       monkeypatch):
    fs2 = tmp_path / "FS2"
    fs2.mkdir()
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setattr(launcher.bridge_install, "install", lambda path: {"updated": False})
    monkeypatch.setattr(launcher, "check_capacity", lambda: [])
    binary = make(tmp_path / "r")
    sess = launcher._prepare(LaunchRequest(binary=binary))[0]
    sess = session.load(sess.id)
    assert (sess.binary, sess.engine, sess.lib_dir) == (binary, *release.engine_of(binary))
    # replay and compare launch `binary` again, so they find the release the same way
    plain = session.load(launcher._prepare(LaunchRequest(binary="/bin/true"))[0].id)
    assert plain.engine is None and plain.lib_dir is None


def test_crash_report_looks_for_the_engines_dump_not_the_scripts(tmp_path, tmp_runtime,
                                                                 monkeypatch):
    sess = _sess(make(tmp_path / "r"))
    sess.engine_pid = 4242
    rows = [{"pid": 4242, "sig": 11, "corefile": "present", "exe": exe, "time": 1, "size": 1}
            for exe in ("/bin/sh", sess.engine)]
    monkeypatch.setattr(crash, "_coredumps_json", lambda since: json.dumps(rows))
    assert crash._find_core(sess, None)["exe"] == sess.engine


def test_two_releases_with_one_script_text_have_two_references(tmp_path, tmp_runtime,
                                                               monkeypatch):
    fs2 = tmp_path / "FS2"
    fs2.mkdir()
    monkeypatch.setenv("FS2PATH", str(fs2))
    a, b = make(tmp_path / "a"), make(tmp_path / "b")
    first = docs.cache_dir(a, [])
    assert docs.cache_dir(b, []) == first                    # the same engine bytes: one cache
    with open(tmp_path / "b" / "bin" / "fs2_open_26_2_0_x64_SSE2", "a", encoding="utf-8") as f:
        f.write("# another build\n")
    assert docs.cache_dir(b, []) != first


def test_the_openal_check_reads_the_bundled_library(tmp_path, monkeypatch):
    # Without the folder ldd names the system's OpenAL while the engine loads the bundled one
    # (release 26.2.0), and the device check would pass on the wrong library.
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        out = "\tlibopenal.so.1 => /r/lib/libopenal.so.1 (0x1)\n"
        return subprocess.CompletedProcess(argv, 0, out, "")
    monkeypatch.setattr(sound.subprocess, "run", run)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    assert sound._openal_lib("/r/bin/fs2_open_x", "/r/lib") == "/r/lib/libopenal.so.1"
    assert seen["argv"] == ["ldd", "/r/bin/fs2_open_x"]
    assert seen["env"]["LD_LIBRARY_PATH"] == "/r/lib"
    monkeypatch.setenv("LD_LIBRARY_PATH", "/my/libs")
    sound._openal_lib("/r/bin/fs2_open_x", "/r/lib")
    assert seen["env"]["LD_LIBRARY_PATH"] == "/r/lib:/my/libs"
    sound._openal_lib("/x/fs2_open")
    assert seen["env"]["LD_LIBRARY_PATH"] == "/my/libs"


def test_a_release_is_scanned_through_its_engine(tmp_path, tmp_runtime):
    binary = make(tmp_path / "r")
    engine = Path(release.engine_of(binary)[0])
    engine.write_bytes(b"\0-seed\0On Ship Damage\0")
    got = features.of(binary)
    assert got["scanned"] is True and got["flags"]["-seed"] and got["hooks"] == ["On Ship Damage"]
    engine.unlink()
    assert features.of(binary)["scanned"] is False           # the script holds none of the strings
