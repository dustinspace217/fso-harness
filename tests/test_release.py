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
from fsoctl.errors import HarnessError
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
    engine, lib_dir = release.engine_of(binary)
    return session.new_session(kind=kind, binary=binary, fs2path="/g", mods=list(mods),
                               mission=None, renderer="opengl", width=640, height=480,
                               switches={"engine": engine, "lib_dir": lib_dir}, allow_eval=False,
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
    GAME.replace("$@", "-nosound $@"),
    GAME.replace("$@", ";reboot $@"),
    GAME.replace('exec "${HERE}"', 'exec "$HERE"'),
    GAME.replace("readlink -f", "readlink"),                 # another folder
    GAME.replace('"${HERE}"/bin', '"${HERE}/bin'),            # a quote left open
    QTFRED.replace("qtfred_26_1_0_20261013_b37cfda56_x64_SSE2-FASTDBG",      # a mix of the two
                   "fs2_open_26_2_0_x64_SSE2").replace('"$@"', "$@"),
    GAME.replace('/lib:"$', '/lib64:"$'),
    GAME.replace('"${HERE}"/lib:"$LD_LIBRARY_PATH"', '"$LD_LIBRARY_PATH":"${HERE}"/lib'),
    GAME + "\n" * release._SIZE_MAX + "echo more\n",           # more text than is read
    GAME.encode() + b"\xff\xfe\x00 payload\n",                # not all of it text
])
def test_any_other_script_is_left_alone(tmp_path, tmp_runtime, monkeypatch, script):
    binary = make(tmp_path / "r")
    data = script if isinstance(script, bytes) else script.encode()
    Path(binary).write_bytes(data)
    # Run as it is, but never silently, and which engine it starts is known all the same: for the
    # hooks and the seed flag, for crash_report and for the api_docs cache (QA WP-1, WP-6, XA-3).
    engine = tmp_path / "r" / "bin" / "fs2_open_26_2_0_x64_SSE2"
    assert release.engine_of(binary) == (str(engine), None)
    sess = _sess(binary)
    assert launcher.engine_command(sess) == [binary] and sess.engine == str(engine)
    (warning,) = launcher._run_by_its_script(sess)
    assert warning.startswith(binary) and "--sound is refused" in warning
    engine.write_bytes(b"\0-seed\0On Ship Damage\0")
    assert features.of(binary)["hooks"] == ["On Ship Damage"]
    monkeypatch.setenv("FS2PATH", str(tmp_path))
    assert docs.cache_dir(binary, []) == docs.cache_dir(str(engine), [])


@pytest.mark.parametrize("script", ["#!/bin/sh\nexec gdb --args $@\n",
                                    GAME.replace("exec ", "exec gdb --args "),
                                    # two engines, the first behind a condition (QA FR-1)
                                    GAME.replace("exec ", 'if [ -n "$D" ]; then\n  exec "${HERE}"'
                                                 "/bin/fs2_open_25_0_0_x64_SSE2 $@\nfi\nexec "),
                                    GAME.replace("bin/fs2_open_26_2_0_x64_SSE2",
                                                 "bin/../../evil/fs2_open_x"),
                                    GAME.replace("fs2_open_26_2_0_x64_SSE2", "fs2_open_gone")])
def test_a_script_that_names_no_engine_beside_it_says_nothing(tmp_path, tmp_runtime, script):
    binary = make(tmp_path / "r", script)
    assert release.engine_of(binary) == (None, None)
    sess = _sess(binary)
    assert sess.engine == binary and launcher.engine_command(sess) == [binary]
    assert launcher._run_by_its_script(sess) == []


def test_an_ordinary_engine_is_its_own(tmp_path, tmp_runtime):
    make(tmp_path / "r")
    engine = str(tmp_path / "r" / "bin" / "fs2_open_26_2_0_x64_SSE2")
    for binary in (engine, "/bin/true", str(tmp_path / "nothing")):
        assert release.engine_of(binary) == (None, None)
        assert launcher._run_by_its_script(_sess(binary)) == []
    assert launcher._run_by_its_script(_sess(str(tmp_path / "r" / "AppRun"))) == []


@pytest.mark.parametrize("name", ["x=y", "x:y", "x;y"])
def test_a_release_under_a_path_env_or_the_loader_misreads_is_run_by_its_script(
        tmp_path, tmp_runtime, name):
    # env would take "x=y/..." for one more variable; the loader splits its list at the other two.
    binary = make(tmp_path / name)
    engine, lib_dir = release.engine_of(binary)
    assert Path(engine).parent == tmp_path / name / "bin" and lib_dir is None
    (warning,) = launcher._run_by_its_script(_sess(binary))
    assert "its path holds one of = : ;" in warning


def test_a_release_session_is_read_by_the_harness_installed_beside_it(tmp_path, tmp_runtime):
    # 2026-12-14: two new record fields made `list`, and with it every launch, fail in the copy of
    # the harness that shared the runtime root. So these two are kept in `switches`.
    sess = _sess(make(tmp_path / "r"))
    rec = json.loads((session.run_dir(sess) / "session.json").read_text(encoding="utf-8"))
    assert not {"engine", "lib_dir"} & set(rec)        # only these two are looked for
    again = session.load(sess.id)
    assert (again.engine, again.lib_dir) == (sess.engine, sess.lib_dir) != (sess.binary, None)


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
        with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as p:
            try:
                args, libs, pid = json.loads(p.communicate(timeout=20)[0])
            finally:
                p.kill()                                     # ended already, unless it hangs
        assert p.returncode == 0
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
    monkeypatch.setattr(game.docs, "cached_reference",
                        lambda b, mods, fs2=None, engine_hash=None: asked.append(b))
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
    monkeypatch.setattr(launcher.bridge_install, "install", lambda path, *_: {"updated": False})
    monkeypatch.setattr(launcher, "check_capacity", lambda: [])
    monkeypatch.setattr(launcher.scope, "state", lambda unit: "inactive")       # issue #87
    binary = make(tmp_path / "r")
    sess = launcher._prepare(LaunchRequest(binary=binary))[0]
    sess = session.load(sess.id)
    assert (sess.binary, sess.engine, sess.lib_dir) == (binary, *release.engine_of(binary))
    assert launcher._repeatability(sess)["level"] == "unseeded"
    # issue #51 QA TA-3: the stamp is the engine's, not its AppRun's
    eng = Path(sess.engine)
    st = eng.stat()
    assert sess.switches["engine_file"] == [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
    assert launcher.engine_file_changed(sess) is False
    os.utime(binary, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))   # the AppRun only
    assert launcher.engine_file_changed(sess) is False
    eng.write_bytes(eng.read_bytes() + b"rebuilt")
    assert launcher.engine_file_changed(sess) is True
    assert any("engine file changed" in n for n in launcher._repeatability(sess)["notes"])
    # replay and compare launch `binary` again, so they find the release the same way
    plain = session.load(launcher._prepare(LaunchRequest(binary="/bin/true"))[0].id)
    assert plain.engine == plain.binary and plain.lib_dir is None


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
    monkeypatch.setattr(launcher.bridge_install, "install", lambda path, *_: {"updated": False})
    monkeypatch.setattr(launcher, "check_capacity", lambda: [])
    monkeypatch.setattr(launcher.scope, "state", lambda unit: "inactive")       # issue #87
    monkeypatch.setattr(sound, "create_sink", lambda sid: 1)
    asked = []
    monkeypatch.setattr(sound, "check_device_names", lambda *args: asked.append(args))
    sess = launcher._prepare(LaunchRequest(binary=make(tmp_path / "r"), sound=True))[0]
    assert asked == [(sess.engine, sess.id, sess.lib_dir, str(fs2))] and sess.lib_dir
    # A changed script goes in as itself: ldd then refuses it. Its engine with no folder would name
    # the system's OpenAL, which that script may well not load.
    changed = make(tmp_path / "c", GAME.replace("exec ", "export A=1\nexec "))
    sess = launcher._prepare(LaunchRequest(binary=changed, sound=True))[0]
    assert asked[1:] == [(changed, sess.id, None, str(fs2))]
    assert session.load(sess.id).engine == str(tmp_path / "c" / "bin" / "fs2_open_26_2_0_x64_SSE2")


def test_a_release_is_scanned_through_its_engine(tmp_path, tmp_runtime):
    binary = make(tmp_path / "r")
    engine = Path(release.engine_of(binary)[0])
    engine.write_bytes(b"\0-seed\0On Ship Damage\0")
    got = features.of(binary)
    assert got["scanned"] is True and got["flags"]["-seed"] and got["hooks"] == ["On Ship Damage"]
    engine.unlink()
    assert features.of(binary)["scanned"] is False           # the script holds none of the strings


@pytest.mark.parametrize("content", [b"", b"engine bytes\0-seed\0"])
def test_the_name_a_launch_records_is_the_name_a_reference_is_filed_under(tmp_path, tmp_runtime,
                                                                       content):
    # issue #51 QA FR-1: features (launch) and docs (api_docs) must name a build alike: a plain
    # file, an empty one and an unpacked release's engine.
    plain = tmp_path / "fs2_open"
    plain.write_bytes(content)
    rel = make(tmp_path / "r")
    for exe in (str(plain), rel):
        engine = Path(release.engine_of(exe)[0] or exe)
        assert features.of(exe)["sha12"] == docs._file_hash(engine)
        assert docs.cache_dir(exe, [], tmp_path).name.startswith(features.of(exe)["sha12"] + "-")


def test_a_launch_finds_the_reference_api_docs_filed(tmp_path, tmp_runtime, monkeypatch):
    # issue #51 QA FR-1, end to end: the launch's own record, the real lookup, a reference filed
    # the way api_docs files it (no hash given), and the check passes.
    fs2 = tmp_path / "FS2"
    fs2.mkdir()
    monkeypatch.setenv("FS2PATH", str(fs2))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(launcher.bridge_install, "install", lambda path, *_: {"updated": False})
    monkeypatch.setattr(launcher, "check_capacity", lambda: [])
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"engine\0-seed\0")
    exe.chmod(0o755)
    sess = session.load(launcher._prepare(LaunchRequest(binary=str(exe)))[0].id)
    dest = docs.cache_dir(str(exe), [], fs2)
    dest.mkdir(parents=True)
    (dest / "scripting.json").write_text(json.dumps({"libraries": {}, "classes": {}}))
    monkeypatch.setattr(docs, "_cache_valid", lambda d: d == dest)
    assert docs.cached_reference(sess.engine, [], Path(sess.fs2path),
                                 sess.switches["engine_hash"]) == dest


def test_a_rebuild_during_api_docs_is_not_filed_under_the_old_name(tmp_path, tmp_runtime,
                                                                   monkeypatch):
    # issue #51 QA FR-4
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"old build")
    dest = docs.cache_dir(str(exe), [], tmp_path)
    monkeypatch.setattr(docs.shadowdir, "make", lambda fs2, where: tmp_path)
    monkeypatch.setattr(docs.paths, "fs2path", lambda: tmp_path)

    def launch(req):
        exe.write_bytes(b"a new build")          # lands between the name and the launch
        s = session.new_session(kind="game", binary=str(exe), fs2path=str(tmp_path), mods=[],
                                mission=None, renderer="opengl", width=1, height=1,
                                switches={"engine_hash": features.file_sha12(exe)},
                                allow_eval=False, extra_args=[])
        return {"id": s.id}
    monkeypatch.setattr(docs.launcher, "launch", launch)
    monkeypatch.setattr(docs.launcher, "stop", lambda sid: {})
    # a missing check would go on to wait for the engine's files: fail fast instead (QA FR2-8)
    monkeypatch.setattr(docs, "_wait_written", lambda shadow, sid: pytest.fail("not refused"))
    with pytest.raises(HarnessError) as e:
        docs._generate(str(exe), [], dest)
    assert "changed while its API reference" in e.value.message



def test_a_rebuild_after_the_scan_is_caught_where_the_image_cannot_be_compared(
        tmp_path, tmp_runtime, monkeypatch):
    # issue #51 QA FR3-1: Windows, a wrapper or a packed AppImage: the stamp after the start
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"old build")
    dest = docs.cache_dir(str(exe), [], tmp_path)
    monkeypatch.setattr(docs.shadowdir, "make", lambda fs2, where: tmp_path)
    monkeypatch.setattr(docs.paths, "fs2path", lambda: tmp_path)
    monkeypatch.setattr(docs.launcher, "runs_launched_file", lambda sess: None)

    def launch(req):
        s = session.new_session(kind="game", binary=str(exe), fs2path=str(tmp_path), mods=[],
                                mission=None, renderer="opengl", width=1, height=1,
                                switches={"engine_hash": features.file_sha12(exe),
                                          "engine_file": launcher.engine_file_stamp(str(exe))},
                                allow_eval=False, extra_args=[])
        new = tmp_path / "built"
        new.write_bytes(b"new build")        # replaced after the scan, before the start
        os.replace(new, exe)
        return {"id": s.id}
    monkeypatch.setattr(docs.launcher, "launch", launch)
    monkeypatch.setattr(docs.launcher, "stop", lambda sid: {})
    monkeypatch.setattr(docs, "_wait_written", lambda shadow, sid: pytest.fail("not refused"))
    with pytest.raises(HarnessError) as e:
        docs._generate(str(exe), [], dest)
    assert "changed while its API reference" in e.value.message


def test_a_running_image_that_is_not_the_scanned_file_files_nothing(tmp_path, tmp_runtime,
                                                                    monkeypatch):
    # issue #51 QA FR3-2: the Linux comparison's own refusal
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"build")
    dest = docs.cache_dir(str(exe), [], tmp_path)
    monkeypatch.setattr(docs.shadowdir, "make", lambda fs2, where: tmp_path)
    monkeypatch.setattr(docs.paths, "fs2path", lambda: tmp_path)
    monkeypatch.setattr(docs.launcher, "runs_launched_file", lambda sess: False)
    monkeypatch.setattr(docs.launcher, "launch", lambda req: {"id": session.new_session(
        kind="game", binary=str(exe), fs2path=str(tmp_path), mods=[], mission=None,
        renderer="opengl", width=1, height=1, switches={"engine_hash": features.file_sha12(exe)},
        allow_eval=False, extra_args=[]).id})
    monkeypatch.setattr(docs.launcher, "stop", lambda sid: {})
    monkeypatch.setattr(docs, "_wait_written", lambda shadow, sid: pytest.fail("not refused"))
    with pytest.raises(HarnessError):
        docs._generate(str(exe), [], dest)


def test_a_script_that_ran_another_engine_files_nothing_under_the_named_one(tmp_path, tmp_runtime,
                                                                           monkeypatch):
    # hook-scan QA HW-1: a changed AppRun is run as it is, while the scan and the reference's
    # name are of the engine its text names. If it starts another engine, the running image
    # is not the named file; "cannot be compared" was let through when the named file had not
    # changed, and one engine's hook list was filed under another's hash, where a launch of
    # that other engine now reads it.
    named = tmp_path / "fs2_open_named"
    named.write_bytes(b"the engine the script names")
    script = tmp_path / "AppRun"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    dest = docs.cache_dir(str(named), [], tmp_path)
    monkeypatch.setattr(docs.shadowdir, "make", lambda fs2, where: tmp_path)
    monkeypatch.setattr(docs.paths, "fs2path", lambda: tmp_path)
    monkeypatch.setattr(docs.platform, "PROC_EXE", True)
    monkeypatch.setattr(docs.launcher, "runs_launched_file", lambda sess: None)
    monkeypatch.setattr(docs.launcher, "launch", lambda req: {"id": session.new_session(
        kind="game", binary=str(script), fs2path=str(tmp_path), mods=[], mission=None,
        renderer="opengl", width=1, height=1, allow_eval=False, extra_args=[],
        switches={"engine": str(named), "engine_hash": features.file_sha12(named),
                  "engine_file": launcher.engine_file_stamp(str(named))}).id})
    monkeypatch.setattr(docs.launcher, "stop", lambda sid: {})
    monkeypatch.setattr(docs, "_wait_written", lambda shadow, sid: pytest.fail("not refused"))
    with pytest.raises(HarnessError) as e:
        docs._generate(str(script), [], dest)
    assert "is not the engine the launched script names" in e.value.message
