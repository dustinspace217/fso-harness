"""Unpacked releases (fsoctl/release.py, issue #17): the harness starts the engine an AppRun names,
with the library folder it sets, and every part that asks "which engine" gets that engine."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fsoctl import (crash, docs, features, game, launcher, record, release, runner, session,
                    sound)
from fsoctl.launcher import LaunchRequest

# The real check, captured at import, before conftest's autouse fixture replaces it.
_REAL_CHECK = sound.check_device_names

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
    (root / "bin" / "fs2_open_25_0_0_x64_SSE2").write_text("another engine", encoding="utf-8")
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
    GAME.replace("fs2_open_26_2_0_x64_SSE2", "fs2_open_26_2_0_x64_SSE2;reboot"),
    GAME.replace("readlink -f", "readlink"),                 # another folder
    GAME.replace('/lib:"$', '/lib64:"$'),
    GAME.replace('"${HERE}"/lib:"$LD_LIBRARY_PATH"', '"$LD_LIBRARY_PATH":"${HERE}"/lib'),
    GAME + "\n" * release._SIZE_MAX + "echo more\n",           # more text than is read
    b"#!/bin/sh\n\xff\xfe\x00 payload\n",                    # not text at all
])
def test_any_other_script_is_left_alone(tmp_path, tmp_runtime, script):
    binary = make(tmp_path / "r")
    data = script if isinstance(script, bytes) else script.encode()
    Path(binary).write_bytes(data)
    assert release.engine_of(binary) is None
    assert launcher.engine_command(_sess(binary)) == [binary]


def test_a_changed_apprun_keeps_its_hooks_and_is_named_in_a_warning(tmp_path, tmp_runtime):
    # QA AT-2/CR-1: run as it is, but never silently, and its engine can still be read.
    binary = make(tmp_path / "r", GAME.replace("exec ", "export MESA_DEBUG=1\nexec "))
    engine = tmp_path / "r" / "bin" / "fs2_open_26_2_0_x64_SSE2"
    engine.write_bytes(b"\0-seed\0On Ship Damage\0")
    assert release.engine_of(binary) is None and release.named_engine(binary) == str(engine)
    assert features.of(binary)["hooks"] == ["On Ship Damage"]
    (warning,) = launcher._unknown_script(_sess(binary))
    assert binary in warning and "crash_report finds no core dump" in warning
    assert launcher._unknown_script(_sess(make(tmp_path / "ok"))) == []
    assert launcher._unknown_script(_sess("/bin/true")) == []


def test_a_record_with_a_field_of_a_newer_version_is_still_read(tmp_path, tmp_runtime):
    # 2026-12-14: this branch's records made `list`, and with it every launch, fail in the
    # installed copy that shared the runtime root.
    sess = _sess("/bin/true")
    path = session.run_dir(sess) / "session.json"
    record_ = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**record_, "from_the_future": 1}), encoding="utf-8")
    assert session.load(sess.id) == sess and session.list_sessions() == [sess]


def test_no_release_where_there_is_none(tmp_path):
    binary = make(tmp_path / "r")
    engine = tmp_path / "r" / "bin" / "fs2_open_26_2_0_x64_SSE2"
    assert release.engine_of(str(engine)) is None            # the engine itself: nothing to add
    engine.unlink()
    assert release.engine_of(binary) is None                 # a script naming an engine not there
    assert release.engine_of(str(tmp_path / "nothing")) is None
    # env would read "x=y/..." as one more variable and the loader splits at the other two, so
    # such a path keeps its script; the engine can still be read
    for name in ("x=y", "x:y", "x;y"):
        odd = make(tmp_path / name)
        assert release.engine_of(odd) is None
        assert Path(release.named_engine(odd)).parent == tmp_path / name / "bin"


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


@pytest.mark.parametrize("network, in_match", [("real", False), ("private", False),
                                               ("sandbox", False), (None, True)])
def test_the_release_is_started_inside_every_wrapper(tmp_path, tmp_runtime, monkeypatch, network,
                                                     in_match):
    # env and its variable come after nsenter, unshare and bwrap: in front of them, or in their
    # own environment, a stranger's libraries would be loaded into the wrapper, on the host.
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(runner.match, "load", lambda mid: None)
    monkeypatch.setattr(runner.match, "nsenter_prefix", lambda m: ["nsenter", "--"])
    sess = _sess(make(tmp_path / "r"), network=network)
    sess.display = ":7"
    if in_match:
        sess.match, sess.role, sess.port = "m0a1b2c3d", "client", 7808
    argv = runner.engine_argv(sess, {}, 3, 4)
    at = argv.index("/usr/bin/env")
    assert argv[at:at + 3] == ["/usr/bin/env", f"LD_LIBRARY_PATH={sess.lib_dir}", sess.engine]
    assert not any("LD_LIBRARY_PATH" in a for a in argv[:at])
    if network == "sandbox":
        assert argv[at - 1] == "--"
        # the whole release folder is shown, so the engine finds its libraries
        assert argv[argv.index(str(tmp_path / "r")) - 1] == "--ro-bind"


def test_a_replay_and_the_lua_check_find_the_release_again(tmp_path, tmp_runtime, monkeypatch):
    fs2 = tmp_path / "FS2"
    fs2.mkdir()
    monkeypatch.setenv("FS2PATH", str(fs2))
    sess = _sess(make(tmp_path / "r"), mods=())
    again = record.launch_request_for(sess)
    assert release.engine_of(again.binary) == (sess.engine, sess.lib_dir)
    # api_docs stores by the AppRun it is given; the lua verb asks by the recorded engine, and keeps
    # doing so when another release is unpacked over the folder (QA AT-3)
    stored = docs.cache_dir(sess.binary, [])
    assert docs.cache_dir(sess.engine, []) == stored
    asked = []
    monkeypatch.setattr(game, "_gate", lambda *a: None)
    monkeypatch.setattr(game, "_require_game", lambda sid: sess)
    monkeypatch.setattr(game.docs, "cached_reference", lambda b, mods: asked.append(b))
    monkeypatch.setattr(game, "call", lambda *a: {})
    game.lua(sess.id, "return 1")
    assert asked == [sess.engine]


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
        seen.update(argv=argv, env=kw["env"], cwd=kw["cwd"])
        out = "\tlibopenal.so.1 => /r (1)/lib/libopenal.so.1 (0x1)\n"
        return subprocess.CompletedProcess(argv, 0, out, "")
    monkeypatch.setattr(sound.subprocess, "run", run)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    assert sound._openal_lib("/r/bin/fs2_open_x", "/r/lib", "/g") == "/r (1)/lib/libopenal.so.1"
    # in the engine's folder: an empty LD_LIBRARY_PATH entry means the current one (QA AT-1)
    assert seen["argv"] == ["ldd", "/r/bin/fs2_open_x"] and seen["cwd"] == "/g"
    assert seen["env"]["LD_LIBRARY_PATH"] == "/r/lib"
    monkeypatch.setenv("LD_LIBRARY_PATH", "/my/libs")
    sound._openal_lib("/r/bin/fs2_open_x", "/r/lib", "/g")
    assert seen["env"]["LD_LIBRARY_PATH"] == "/r/lib:/my/libs"
    sound._openal_lib("/x/fs2_open", None, "/g")
    assert seen["env"]["LD_LIBRARY_PATH"] == "/my/libs"


def test_the_launchs_sound_check_gets_the_engine_and_its_libraries(tmp_path, monkeypatch):
    # From the launch's call down to both children: ldd and the one that lists the devices.
    got = []

    def run(argv, **kw):
        got.append((kw["env"].get("LD_LIBRARY_PATH"), kw["cwd"]))
        names = {"playback": [sound.sink_name("s1")], "capture": [sound.capture_name("s1")]}
        out = ("\tlibopenal.so.1 => /r/lib/libopenal.so.1 (0x1)\n" if argv[0] == "ldd"
               else json.dumps(names))
        return subprocess.CompletedProcess(argv, 0, out, "")
    monkeypatch.setattr(sound.subprocess, "run", run)
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    _REAL_CHECK("/r/bin/fs2_open_x", "s1", "/r/lib", "/g")
    assert got == [("/r/lib", "/g")] * 2


def test_a_release_launched_with_sound_is_checked_by_its_engine(tmp_path, tmp_runtime,
                                                                monkeypatch):
    fs2 = tmp_path / "FS2"
    fs2.mkdir()
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setattr(launcher.bridge_install, "install", lambda path: {"updated": False})
    monkeypatch.setattr(launcher, "check_capacity", lambda: [])
    monkeypatch.setattr(sound, "create_sink", lambda sid: 1)
    asked = []
    monkeypatch.setattr(sound, "check_device_names", lambda *args: asked.append(args))
    sess = launcher._prepare(LaunchRequest(binary=make(tmp_path / "r"), sound=True))[0]
    assert asked == [(sess.engine, sess.id, sess.lib_dir, str(fs2))] and sess.lib_dir


def test_a_release_is_scanned_through_its_engine(tmp_path, tmp_runtime):
    binary = make(tmp_path / "r")
    engine = Path(release.engine_of(binary)[0])
    engine.write_bytes(b"\0-seed\0On Ship Damage\0")
    got = features.of(binary)
    assert got["scanned"] is True and got["flags"]["-seed"] and got["hooks"] == ["On Ship Damage"]
    engine.unlink()
    assert features.of(binary)["scanned"] is False           # the script holds none of the strings
