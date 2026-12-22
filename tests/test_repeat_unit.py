"""Seeds, the engine feature scan and the repeatability report (2026-12-05).

What these pin: a launch passes a recorded -seed (random unless given, none with 0, never for
multiplayer), replay and compare reuse one, and the bridge is told only the hooks the build has,
because engine.addHook with an unknown name ends a -noninteractive session.
"""
import os
import sys
import time
from pathlib import Path

import pytest

from fsoctl import compare, docs, features, launcher, record, session
from fsoctl.errors import EXIT_USAGE, HarnessError
from fsoctl.launcher import LaunchRequest

IMAGE = (b"junk\0-seed\0more\0-fixed_dt\0On Ship Damage\0Called On Ship Arrive hook\0"
         b"On Ship Depart\0")


def test_scan_finds_names_that_stand_alone():
    found = features.scan_bytes(IMAGE)
    assert found["flags"]["-seed"] and found["flags"]["-fixed_dt"]
    assert not found["flags"]["-headless"]
    assert found["hooks"] == ["On Ship Damage", "On Ship Depart"]


def test_scan_ignores_names_inside_longer_strings():
    # "On Ship Arrive" appears only inside a help text: it must not count, or the bridge would
    # ask a build without the hook for it.
    assert "On Ship Arrive" not in features.scan_bytes(IMAGE)["hooks"]
    assert features.scan_bytes(b"\0-seedx\0")["flags"]["-seed"] is False


def test_of_scans_once_and_reads_the_cache_after(tmp_runtime, tmp_path, monkeypatch):
    tmp_runtime.mkdir(parents=True, exist_ok=True)
    binary = tmp_path / "fs2_open"
    binary.write_bytes(IMAGE)
    first = features.of(str(binary))
    assert first["hooks"] == ["On Ship Damage", "On Ship Depart"]
    monkeypatch.setattr(features, "_scan_file", lambda b: pytest.fail("scanned twice"))
    assert features.of(str(binary)) == first


def test_of_a_missing_binary_offers_nothing(tmp_runtime):
    got = features.of("/no/such/binary")
    assert got["hooks"] == [] and not any(got["flags"].values())


@pytest.mark.parametrize(("seed", "extra", "flags", "multi", "level"), [
    (None, [], {}, False, "unseeded"),
    (5, [], {}, False, "seeded"),
    (5, ["-headless", "-fixed_dt", "0.02"], {"-headless": True, "-fixed_dt": True}, False,
     "fixed_step"),
    (5, ["-headless", "-fixed_dt", "0.02"], {}, False, "seeded"),    # the build lacks them
    (5, [], {}, True, "multiplayer"),
])
def test_repeatability_levels(seed, extra, flags, multi, level):
    r = features.repeatability(seed, extra, {"flags": flags}, multiplayer=multi)
    assert r["level"] == level
    assert r["seed"] == (None if multi else seed)


def test_resolve_seed():
    assert launcher.resolve_seed(LaunchRequest(binary="x", seed=42)) == 42
    assert launcher.resolve_seed(LaunchRequest(binary="x", seed=0)) is None
    picked = launcher.resolve_seed(LaunchRequest(binary="x"))
    assert 1 <= picked <= launcher.SEED_MAX
    assert launcher.resolve_seed(LaunchRequest(binary="x", match="m0", role="host")) is None
    assert launcher.resolve_seed(LaunchRequest(binary="x", kind="qtfred")) is None


def _sess(tmp_runtime, **kw):
    base = dict(kind="game", binary="/x/fs2_open", fs2path="/g", mods=[], mission="m.fs2",
                renderer="opengl", width=1280, height=720, switches={"seed": 99},
                allow_eval=False, extra_args=[])
    base.update(kw)
    return session.new_session(**base)


def test_argv_passes_the_recorded_seed(tmp_runtime):
    argv = launcher.build_argv(_sess(tmp_runtime))
    assert argv[argv.index("-seed") + 1] == "99"


def test_argv_has_no_seed_when_none_was_recorded(tmp_runtime):
    assert "-seed" not in launcher.build_argv(_sess(tmp_runtime, switches={"seed": None}))


def test_argv_has_no_seed_for_multiplayer(tmp_runtime):
    s = _sess(tmp_runtime, role="host", match="m01234567", port=7808)
    assert "-seed" not in launcher.build_argv(s)


def test_seed_as_an_extra_argument_is_refused(tmp_runtime):
    with pytest.raises(HarnessError) as e:
        launcher._check_extra_args(LaunchRequest(binary="x", extra_args=["-SEED", "4"]))
    assert e.value.code == EXIT_USAGE and "--seed" in e.value.hint


@pytest.mark.parametrize("bad", [-1, launcher.SEED_MAX + 1, True, 1.5])
def test_out_of_range_seeds_are_refused(tmp_runtime, bad):
    with pytest.raises(HarnessError) as e:
        launcher._validate(LaunchRequest(binary=sys.executable, seed=bad))
    assert e.value.code == EXIT_USAGE and "seed" in e.value.message    # the seed check, not another


@pytest.mark.parametrize("good", [0, 1, launcher.SEED_MAX])
def test_seeds_at_the_edges_of_the_range_pass(tmp_runtime, good):
    launcher._validate(LaunchRequest(binary=sys.executable, seed=good))   # no error (TA-16)


def test_a_drawn_shared_seed_is_always_a_real_seed(monkeypatch):
    # QA MU-23: 0 would mean "no seed" for both runs, SEED_MAX + 1 would be refused
    monkeypatch.setattr(compare.secrets, "randbelow", lambda n: 0)
    assert compare.shared_seed({})["seed"] == 1
    monkeypatch.setattr(compare.secrets, "randbelow", lambda n: n - 1)
    assert compare.shared_seed({})["seed"] == launcher.SEED_MAX


def test_replay_reuses_the_recorded_seed(tmp_runtime):
    assert record.launch_request_for(_sess(tmp_runtime)).seed == 99


def test_replay_of_an_unseeded_run_stays_unseeded(tmp_runtime):
    req = record.launch_request_for(_sess(tmp_runtime, switches={}))
    assert req.seed == 0


def test_split_seed():
    assert record.split_seed(["-window", "-seed", "-7", "-x"]) == (["-window", "-x"], 7)
    assert record.split_seed(["-seed", "abc"]) == (["-seed", "abc"], None)
    assert record.split_seed(["-window"]) == (["-window"], None)


def test_compare_gives_both_runs_one_seed():
    both = compare.shared_seed({"mission": "m.fs2"})
    assert 1 <= both["seed"] <= launcher.SEED_MAX
    assert compare.shared_seed({"seed": 0}) == {"seed": 0}       # the caller's choice stands
    assert compare.shared_seed({"seed": None})["seed"] >= 1      # a null is no choice (CR-25)


def test_switches_carry_seed_and_the_builds_hooks(tmp_runtime, monkeypatch):
    monkeypatch.setattr(features, "of", lambda b: {"flags": {"-seed": True},
                                                   "hooks": ["On Ship Damage"], "sha12": "abc"})
    # a stamp the launch really stores (QA TA-2: a pinned None let a mutant switch #51 off)
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    sw = launcher._repeat_switches(LaunchRequest(binary="x", seed=3))
    assert sw == {"seed": 3, "hooks": ["On Ship Damage"], "hooks_from": "scan",
                  "hooks_mismatch": [], "hooks_unread": None, "poll_events": True,
                  "observe": launcher.OBSERVE_LEVEL, "engine_file": [1, 2, 3, 4],
                  "engine_hash": "abc",
                  "features": {"flags": {"-seed": True}, "hooks": ["On Ship Damage"],
                               "sha12": "abc"}}
    # a build without -seed gets none: the engine would show a dialog for an unknown flag (WP-11)
    monkeypatch.setattr(features, "of", lambda b: {"flags": {"-seed": False},
                                                   "hooks": ["On Ship Damage"], "scanned": True})
    assert launcher._repeat_switches(LaunchRequest(binary="x", seed=3))["seed"] is None
    # a build that could not be scanned (an AppImage) keeps its seed; its hooks are off and
    # unlisted, not "absent" (FR6-1)
    monkeypatch.setattr(features, "of", lambda b: {"flags": dict.fromkeys(features.FLAGS, False),
                                                   "hooks": [], "scanned": False})
    sw = launcher._repeat_switches(LaunchRequest(binary="x", seed=3))
    assert sw["seed"] == 3 and sw["hooks"] is None
    # no seed asked for: none passed, since an unscanned engine may predate -seed (FR7-6)
    assert launcher._repeat_switches(LaunchRequest(binary="x"))["seed"] is None


SHA = "0123456789ab"


def _feats(hooks, **more):
    """A scan result as features.of returns one for a file it could read as an engine."""
    return {"flags": {"-seed": True}, "hooks": list(hooks), "scanned": True, "sha12": SHA, **more}


def test_the_builds_own_reference_adds_the_hooks_a_scan_missed(tmp_runtime, monkeypatch):
    # GCC release builds store "On Message Received" in pieces, so the scan misses it (26.1.0
    # and master of 2026-12-20, probe-results section 31); the reference api_docs made for the
    # build is the engine's own list
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    monkeypatch.setattr(features, "of", lambda b: _feats(["On Ship Arrive", "On State End"]))
    asked = []
    monkeypatch.setattr(docs, "reference_for", lambda sha: (asked.append(sha), None))  # none
    sw = launcher._repeat_switches(LaunchRequest(binary="x"))
    assert (sw["hooks"], sw["hooks_from"], asked) == (["On Ship Arrive", "On State End"], "scan",
                                                      [SHA])
    monkeypatch.setattr(docs, "reference_for", lambda sha: ({
        "On Message Received", "On Ship Arrive", "On State End", "On Frame"} if sha == SHA
        else None, None))
    sw = launcher._repeat_switches(LaunchRequest(binary="x"))
    # in features.HOOKS order, only names the bridge has a function for
    assert (sw["hooks"], sw["hooks_from"]) == (
        ["On Ship Arrive", "On Message Received", "On State End"], "reference")
    assert sw["hooks_mismatch"] == []
    # the scan as recorded stays what the scan found
    assert sw["features"]["hooks"] == ["On Ship Arrive", "On State End"]


def test_a_reference_is_used_only_for_an_engine_the_scan_read(tmp_runtime, monkeypatch):
    # A file the scan cannot read as an engine still has a hash: a wrapper script that picks
    # between engines, a packed AppImage. A reference filed under a script's hash describes
    # whichever engine the script started when api_docs ran, and a hook of another engine ends
    # the session (QA: four seats). Such a launch gets no list, as before.
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    monkeypatch.setattr(docs, "reference_for", lambda sha: ({"On Ship Damage"}, None))
    monkeypatch.setattr(features, "of", lambda b: {
        "flags": dict.fromkeys(features.FLAGS, False), "hooks": [], "scanned": False,
        "sha12": SHA})
    sw = launcher._repeat_switches(LaunchRequest(binary="x"))
    assert (sw["hooks"], sw["hooks_from"]) == (None, None)
    # a scan entry with no usable hash (a damaged cache file) asks for nothing
    asked = []
    monkeypatch.setattr(docs, "reference_for", lambda sha: (asked.append(sha), None))
    for bad in (None, 42, ["x"]):
        monkeypatch.setattr(features, "of", lambda b, bad=bad: _feats(["On Ship Arrive"],
                                                                      sha12=bad))
        sw = launcher._repeat_switches(LaunchRequest(binary="x"))
        assert (sw["hooks"], sw["hooks_from"]) == (["On Ship Arrive"], "scan")
    assert asked == []


def test_a_reference_that_lacks_a_hook_the_scan_found_is_not_believed(tmp_runtime, monkeypatch):
    # each of the names is in the engine only where its hook is registered, so a scan that
    # found one a reference does not list means the reference is not this binary's (or its
    # format changed): the scan's list stands, and the launch says so
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    monkeypatch.setattr(features, "of", lambda b: _feats(["On Ship Arrive", "On State End"]))
    monkeypatch.setattr(docs, "reference_for", lambda sha: ({"On Ship Arrive",
                                                             "On Message Received"}, None))
    sw = launcher._repeat_switches(LaunchRequest(binary="x"))
    assert (sw["hooks"], sw["hooks_from"]) == (["On Ship Arrive", "On State End"], "scan")
    assert sw["hooks_mismatch"] == ["On State End"]


def test_a_build_whose_strings_are_hidden_is_reported_as_unscanned():
    # QA FR6-1: a Linux release AppImage keeps its engine in a compressed squashfs
    assert features.scan_bytes(b"\x7fELF compressed squashfs payload")["scanned"] is False
    assert features.scan_bytes(b"\0-seed\0")["scanned"] is True
    note = features.repeatability(3, [], {"flags": {}, "hooks": [], "scanned": False})["notes"]
    assert any("could not be scanned" in n for n in note)
    assert launcher._repeat_switches(LaunchRequest(binary="x", kind="qtfred")) == {
        "seed": None, "hooks": [], "poll_events": False, "observe": 0}


def test_a_requested_seed_that_is_not_passed_is_named_in_the_warnings():
    # the reply would otherwise only show seed null, like a launch that asked for none
    req = LaunchRequest(binary="x", seed=7)
    assert "seed 7 was not passed" in launcher._dropped_seed(req, {"seed": None})
    assert launcher._dropped_seed(req, {"seed": 7}) is None                  # it was passed
    assert launcher._dropped_seed(LaunchRequest(binary="x"), {"seed": None}) is None    # none asked
    assert launcher._dropped_seed(LaunchRequest(binary="x", seed=0), {"seed": None}) is None
    multi = LaunchRequest(binary="x", seed=7, role="client", match="m0a1b2c3d")
    assert launcher._dropped_seed(multi, {"seed": None}) is None    # a netgame never takes one
    fred = LaunchRequest(binary="x", seed=7, kind="qtfred")
    assert launcher._dropped_seed(fred, {"seed": None}) is None     # nor does the editor



def test_engine_file_stamp_and_change(tmp_runtime, tmp_path):
    # issue #51: the launch stamps the engine file; a rebuild in place reads as changed.
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"one")
    stamp = launcher.engine_file_stamp(str(exe))
    s = _sess(tmp_runtime, binary=str(exe), switches={"seed": 1, "engine_file": stamp})
    assert launcher.engine_file_changed(s) is False
    exe.write_bytes(b"three")
    assert launcher.engine_file_changed(s) is True
    assert launcher.engine_file_changed(_sess(tmp_runtime, binary=str(exe))) is None


def test_every_part_of_the_stamp_counts(tmp_runtime, tmp_path):
    # QA TA-7/CR-3: the time and the inode each make a change, set exactly (no clock races);
    # the device is not varied here (QA FR-8).
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"one")
    st = exe.stat()
    stamp = launcher.engine_file_stamp(str(exe))
    s = _sess(tmp_runtime, binary=str(exe), switches={"seed": 1, "engine_file": stamp})
    os.utime(exe, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))           # mtime only
    assert launcher.engine_file_changed(s) is True
    exe.write_bytes(b"two")                                                   # same size...
    os.utime(exe, ns=(st.st_atime_ns, st.st_mtime_ns))                       # ...same time
    assert launcher.engine_file_changed(s) is False, "the same file, rewritten in place"
    new = tmp_path / "built"
    new.write_bytes(b"two")
    os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(new, exe)                       # a replacement: a new inode, size and time equal
    assert launcher.engine_file_changed(s) is True
    # an older two-number stamp ([size, mtime_ns]) still compares
    old = _sess(tmp_runtime, binary=str(exe), switches={"engine_file": [3, st.st_mtime_ns]})
    assert launcher.engine_file_changed(old) is False


def test_a_deleted_engine_file_reads_as_changed(tmp_runtime, tmp_path):
    # QA CR-4/TA-8: a newer release removed the old folder, or a build tree was cleaned
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"one")
    s = _sess(tmp_runtime, binary=str(exe),
              switches={"engine_file": launcher.engine_file_stamp(str(exe))})
    exe.unlink()
    assert launcher.engine_file_changed(s) is True


def test_the_note_is_absent_while_the_file_is_unchanged(tmp_runtime, tmp_path, monkeypatch):
    # QA TA-4: an always-on note would say the file changed when it has not
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"one")
    feats = {"flags": {"-seed": True}, "hooks": [], "scanned": True}
    for sw in ({"seed": 4, "engine_file": launcher.engine_file_stamp(str(exe)),
                "features": feats},
               {"seed": 4, "features": feats}):                       # an older record
        r = launcher._repeatability(_sess(tmp_runtime, binary=str(exe), switches=sw))
        assert not any("engine file changed" in n for n in r["notes"]), r


def test_an_older_record_scans_the_engine_it_names(tmp_runtime, tmp_path, monkeypatch):
    # QA TA-5: a record from before #51 has no scan of its own
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"one")
    asked = []
    monkeypatch.setattr(features, "of", lambda b: asked.append(b) or {
        "flags": {"-seed": True, "-headless": True, "-fixed_dt": True}, "hooks": [],
        "scanned": True})
    s = _sess(tmp_runtime, binary=str(exe), switches={"seed": 5})
    s.extra_args = ["-headless", "-fixed_dt", "0.02"]
    assert launcher._repeatability(s)["level"] == "fixed_step"
    assert asked == [s.engine]


def test_the_bridge_is_not_given_the_host_only_switches():
    # QA CR-9/TA-10
    sw = launcher._bridge_switches({"seed": 1, "engine_file": [1, 2, 3, 4], "features": {},
                                    "engine_hash": "abc"})
    assert sw == {"seed": 1}


def test_repeatability_uses_the_launch_s_scan(tmp_runtime, tmp_path, monkeypatch):
    # issue #51: the note describes the engine that runs, not a file put there since.
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"one")
    monkeypatch.setattr(features, "of", lambda b: (_ for _ in ()).throw(AssertionError("rescan")))
    s = _sess(tmp_runtime, binary=str(exe), switches={
        "seed": 4, "engine_file": [1, 1],
        "features": {"flags": {"-seed": True, "-headless": False, "-fixed_dt": False},
                     "hooks": [], "scanned": True}})
    r = launcher._repeatability(s)
    assert r["level"] == "seeded"
    assert any("engine file changed" in n for n in r["notes"])



@pytest.mark.linux
def test_the_running_image_is_compared_with_the_launch_stamp(tmp_runtime, tmp_path):
    # issue #51 QA FR-2: /proc/<pid>/exe is the running image; this test's own process stands in
    exe = Path(os.readlink(f"/proc/{os.getpid()}/exe"))
    s = _sess(tmp_runtime, binary=str(exe),
              switches={"engine_file": launcher.engine_file_stamp(str(exe))})
    s.engine_pid = os.getpid()
    assert launcher.runs_launched_file(s) is True
    other = tmp_path / "other"
    other.write_bytes(b"x")
    s.switches["engine_file"] = launcher.engine_file_stamp(str(other))
    assert launcher.runs_launched_file(s) is False
    s.engine_pid = None
    assert launcher.runs_launched_file(s) is None


@pytest.mark.linux
def test_a_wrapper_or_appimage_launch_cannot_be_asked(tmp_runtime, tmp_path):
    # issue #51 QA FR2-1: the process runs another file by design; "cannot be asked", never False
    script = tmp_path / "gamemoderun-fso"
    script.write_bytes(b"#!/bin/sh\nexec fs2_open\n")
    s = _sess(tmp_runtime, binary=str(script),
              switches={"engine_file": launcher.engine_file_stamp(str(script))})
    s.engine_pid = os.getpid()                 # runs python, not the script
    assert launcher.runs_launched_file(s) is None


def test_an_in_place_rewrite_with_its_times_restored_is_scanned_again(tmp_runtime, tmp_path):
    # issue #51 QA FR2-8: same inode, same size, mtime put back; only ctime tells
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"aaaa")
    first = features.of(str(exe))["sha12"]
    st = exe.stat()
    time.sleep(0.02)                            # a later change time than the first write
    with open(exe, "r+b") as f:
        f.write(b"bbbb")
    os.utime(exe, ns=(st.st_atime_ns, st.st_mtime_ns))
    if exe.stat().st_ctime_ns == st.st_ctime_ns:
        pytest.skip("this filesystem's change time is too coarse to tell the rewrite")
    assert features.of(str(exe))["sha12"] != first


def test_a_same_size_replacement_with_its_time_kept_is_scanned_again(tmp_runtime, tmp_path):
    # issue #51 QA FR-3: the cached scan names the reference now, so cp -p must not reuse it
    exe = tmp_path / "fs2_open"
    exe.write_bytes(b"aaaa")
    first = features.of(str(exe))["sha12"]
    st = exe.stat()
    new = tmp_path / "new"
    new.write_bytes(b"bbbb")
    os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(new, exe)
    assert features.of(str(exe))["sha12"] != first


@pytest.mark.linux
def test_an_in_place_rewrite_before_the_start_is_not_the_launched_file(tmp_runtime, tmp_path):
    # issue #51 QA XFA-4: same inode, other contents and time: the whole stamp must match
    exe = Path(os.readlink(f"/proc/{os.getpid()}/exe"))
    stamp = launcher.engine_file_stamp(str(exe))
    s = _sess(tmp_runtime, binary=str(exe), switches={"engine_file": [*stamp[:3], stamp[3] + 1]})
    s.engine_pid = os.getpid()
    assert launcher.runs_launched_file(s) is False


# ---- what a launch says about a hook list that is a scan's ---------------------------------------
def _hooked(tmp_runtime, hooks, source, mismatch=(), **kw):
    sw = {"seed": 99, "hooks": hooks, "hooks_from": source, "hooks_mismatch": list(mismatch),
          "features": {"flags": dict.fromkeys(features.FLAGS, True), "hooks": hooks or [],
                       "scanned": hooks is not None}}
    return _sess(tmp_runtime, switches=sw, **kw)


def test_a_launch_says_when_a_scan_found_fewer_hooks_than_the_bridge_can_use(tmp_runtime):
    most = [h for h in features.HOOKS if h not in ("On Message Received", "On Ship Damage")]
    note = launcher._hook_note(_hooked(tmp_runtime, most, "scan"))
    assert note.startswith("a scan of the engine file found no On Ship Damage, On Message "
                           "Received: the build lacks them or stores the name in pieces")
    assert note.endswith("run `api_docs` for this build once and later launches use the "
                         "engine's own list")
    # a sandboxed session is never pointed at api_docs, which runs a build outside the sandbox
    boxed = launcher._hook_note(_hooked(tmp_runtime, most, "scan", network="sandbox"))
    assert boxed.startswith("a scan of the engine file found no On Ship Damage, On Message ")
    assert "run `api_docs`" not in boxed and boxed.endswith(
        "its API reference would settle it, but api_docs runs a build outside the sandbox")
    # nothing to say: every hook found; the engine's own list; no list at all; not a game
    assert launcher._hook_note(_hooked(tmp_runtime, list(features.HOOKS), "scan")) is None
    assert launcher._hook_note(_hooked(tmp_runtime, most, "reference")) is None
    assert launcher._hook_note(_hooked(tmp_runtime, None, None)) is None
    assert launcher._hook_note(_hooked(tmp_runtime, [], "scan", kind="qtfred")) is None
    assert launcher._hook_note(_sess(tmp_runtime)) is None           # a record from before


def test_a_launch_says_when_a_cached_reference_was_not_believed(tmp_runtime):
    every = list(features.HOOKS)
    note = launcher._hook_note(_hooked(tmp_runtime, every, "scan", ["On State End"]))
    assert note == ("the cached API reference of this build does not list On State End, which a "
                    "scan of the engine file found, so it was not believed and the hook list is "
                    "the scan's; `api_docs --refresh` remakes the reference")
    boxed = launcher._hook_note(_hooked(tmp_runtime, every, "scan", ["On State End"],
                                        network="sandbox"))
    assert "api_docs" not in boxed and boxed.endswith("the hook list is the scan's")


def test_the_repeatability_note_names_the_hooks_a_session_was_not_handed(tmp_runtime):
    most = [h for h in features.HOOKS if h != "On Message Received"]
    assert launcher._repeatability(_hooked(tmp_runtime, most, "scan"))["hooks_off"] == [
        "On Message Received"]
    assert launcher._repeatability(_hooked(tmp_runtime, list(features.HOOKS), "reference"))[
        "hooks_off"] == []
    # no list (a file the scan could not read; a record from before): nothing claimed
    assert "hooks_off" not in launcher._repeatability(_hooked(tmp_runtime, None, None))
    assert "hooks_off" not in launcher._repeatability(_sess(tmp_runtime))


def test_a_launch_names_a_remedy_that_can_work(tmp_runtime):
    # QA HF-4: a reference that is cached and unusable makes plain api_docs answer "cached"
    most = [h for h in features.HOOKS if h != "On Message Received"]
    head = ("a scan of the engine file found no On Message Received: the build lacks them or "
            "stores the name in pieces, and no record that needs them is written; ")

    def note(unread, **kw):
        s = _hooked(tmp_runtime, most, "scan", **kw)
        s.switches["hooks_unread"] = unread
        return launcher._hook_note(s)
    assert note(None) == head + launcher._HOOK_REMEDY[None]
    assert note("unusable") == head + (
        "an API reference of this build is cached but could not be used for the list (damaged, "
        "or a format this harness does not read): `api_docs --refresh` remakes it, and if this "
        "warning stays after that, the format is the cause")
    # the folder named is the one a launch looks at, wherever XDG_CACHE_HOME puts it (QA HW-4)
    assert note("cut").startswith(head + f"the API reference cache ({docs._cache_root()}) "
                                  "holds more entries than a launch looks at")
    # with no home folder to name, the text still says which folder is meant

    def no_home():
        raise RuntimeError("Could not determine home directory.")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(docs, "_cache_root", no_home)
        assert note("cut").startswith(head + "the API reference cache (fso-harness/docs in the "
                                      "user's cache folder) holds more entries")
    # a sandboxed session is told no tool, whatever the cache holds
    for unread in (None, "unusable", "cut"):
        assert note(unread, network="sandbox") == head + launcher._HOOK_REMEDY["sandbox"]
    # a disbelieved reference AND hooks the scan missed: both are said (QA HF-13)
    s = _hooked(tmp_runtime, most, "scan", ["On State End", "On Ship Arrive"])
    said = launcher._hook_note(s)
    assert said.startswith("the cached API reference of this build does not list On State End, "
                           "On Ship Arrive, which a scan")
    assert said.endswith("; a scan of the engine file found no On Message Received: the build "
                         "lacks them or stores the name in pieces, and no record that needs "
                         "them is written")


def test_the_launch_keeps_why_a_cached_reference_gave_no_list(tmp_runtime, monkeypatch):
    # one look at the cache answers both "which hooks" and "why none" (QA HW-4: a second
    # listing could disagree with the first while api_docs was publishing)
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    asked = []
    monkeypatch.setattr(docs, "reference_for", lambda sha: (asked.append(sha), "unusable"))
    monkeypatch.setattr(features, "of", lambda b: _feats(["On Ship Arrive"]))
    sw = launcher._repeat_switches(LaunchRequest(binary="x"))
    assert (sw["hooks_from"], sw["hooks_unread"], asked) == ("scan", "unusable", [SHA])
    # a record that holds some other word (a damaged record) still gets the plain remedy
    s = _hooked(tmp_runtime, ["On Ship Arrive"], "scan")
    s.switches["hooks_unread"] = "something else"
    assert launcher._hook_note(s).endswith(launcher._HOOK_REMEDY[None])


# ---- a hook only a standalone uses (issue #89) ---------------------------------------------------
GOALS = "On Mission Goal Status Changed"


@pytest.mark.parametrize("reference", [False, True])
def test_only_a_standalone_is_handed_the_goal_hook(tmp_runtime, monkeypatch, reference):
    # a player's session logs goals by looking at them once a second; handed the hook too, a
    # build without it (before 2025-01) would be warned about and compared as lacking something
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    monkeypatch.setattr(features, "of", lambda b: _feats(["On Ship Arrive", GOALS]))
    offered = {"On Ship Arrive", "On State End", GOALS} if reference else None
    monkeypatch.setattr(docs, "reference_for", lambda sha: (offered, None))
    rest = ["On Ship Arrive", "On State End"] if reference else ["On Ship Arrive"]
    for role, want in ((None, rest), ("client", rest), ("host", rest),
                       ("standalone", [*rest, GOALS])):
        sw = launcher._repeat_switches(LaunchRequest(binary="x", role=role,
                                                     match="m0a1b2c3d" if role else None))
        assert (sw["hooks"], sw["hooks_mismatch"]) == (want, []), role


def test_a_player_session_never_hears_of_the_goal_hook(tmp_runtime):
    most = [h for h in features.HOOKS if h != GOALS]
    assert features.hooks_for(None) == features.hooks_for("client") == tuple(most)
    assert features.hooks_for("standalone") == features.HOOKS
    for role in (None, "client", "host"):
        s = _hooked(tmp_runtime, most, "scan", role=role)
        assert launcher._hook_note(s) is None
        assert launcher._repeatability(s)["hooks_off"] == []
    s = _hooked(tmp_runtime, most, "scan", role="standalone")
    assert launcher._hook_note(s).startswith(f"a scan of the engine file found no {GOALS}: ")
    assert launcher._repeatability(s)["hooks_off"] == [GOALS]


def test_a_reference_that_lacks_the_goal_hook_the_scan_found_is_believed_by_no_role(
        tmp_runtime, monkeypatch):
    # the mismatch judges the reference (another build's, or another format), whoever asks: one
    # of two sessions of a build believing it could be handed a hook the build lacks
    monkeypatch.setattr(launcher, "engine_file_stamp", lambda b: [1, 2, 3, 4])
    monkeypatch.setattr(features, "of", lambda b: _feats(["On Ship Arrive", GOALS]))
    monkeypatch.setattr(docs, "reference_for", lambda sha: (
        {"On Ship Arrive", "On Message Received"}, None))
    for role, hooks in ((None, ["On Ship Arrive"]), ("client", ["On Ship Arrive"]),
                        ("standalone", ["On Ship Arrive", GOALS])):
        sw = launcher._repeat_switches(LaunchRequest(binary="x", role=role,
                                                     match="m0a1b2c3d" if role else None))
        assert (sw["hooks_from"], sw["hooks_mismatch"], sw["hooks"]) == ("scan", [GOALS],
                                                                        hooks), role
