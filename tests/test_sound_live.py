"""--sound's guard against the user's real sound server: where do a session's streams land?

    bounded-run pytest -m sound -p no:xdist

Everything else about --sound is tested with pactl faked (test_sound.py), which cannot see whether
PipeWire honours the variables sound.session_env sets. These tests play silence into a session
sink of their own and unload it again. None opens the DEFAULT capture device: were the pin broken
that would open the user's microphone, so default capture is not covered here (it was not run in
the 2026-12-11 probes either; ALSA's default capture was, and landed on the monitor). One leg comes
close: the first test unloads the sink under a capture stream, and were node.dont-reconnect lost,
that stream would move to the microphone for the second the test then waits (its samples are
thrown away).
"""
import json
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

from fsoctl import sound

pytestmark = pytest.mark.sound
HOLD = Path(__file__).with_name("openal_hold.py")
SID = "s0fe1ab2c"
_WAIT = 10.0                 # seconds a child has to say "ready", or a stream to appear


def _pulse(*args):
    """`pactl -f json <args>` on the real server, parsed."""
    return json.loads(sound._pactl("-f", "json", *args))


@pytest.fixture
def sink(tmp_runtime, monkeypatch):
    """A session's null sink on the real server; unloaded afterwards whatever happened. Skips on
    a machine without a sound server.

    WHY a fixed root tag: a run killed mid-test (bounded-run, Ctrl+C) leaves its sink behind, and
    with tmp_runtime's tag no `cleanup` would ever match it: it would stay in the desktop's list of
    outputs until the sound server restarts (QA FR-3). With one tag for these tests, the next run
    unloads what the last one left."""
    monkeypatch.setattr(sound, "root_tag", lambda: "lvtest")
    try:
        orphans, _ = sound.orphan_sinks(set())
        for module, name in orphans:
            sound.remove_sink(module, name.rsplit("_", 1)[1])
        module = sound.create_sink(SID)
    except sound.HarnessError as e:
        pytest.skip(f"no sound server to test against: {e.message}")
    yield module
    sound.remove_sink(module, SID)


@pytest.fixture
def engine_like(tmp_path):
    """Return start(argv, **inherited): a child with the environment a --sound engine gets (a
    private home and runtime folder, sound.session_env), ended after the test."""
    procs = []

    def start(argv, **inherited):
        for name in ("home", "run"):
            (tmp_path / name).mkdir(mode=0o700, exist_ok=True)
        env = sound.session_env({"PATH": os.environ["PATH"], **inherited}, SID)
        env.update(HOME=str(tmp_path / "home"), XDG_CONFIG_HOME=str(tmp_path / "home"),
                   XDG_RUNTIME_DIR=str(tmp_path / "run"))
        procs.append(subprocess.Popen(argv, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True))
        return procs[-1]
    yield start
    for p in procs:
        p.kill()
        p.wait(timeout=5)


def _streams(pid, kind="sink-inputs"):
    """The process's playback (or "source-outputs": capture) streams, with the device's name."""
    key = "sink" if kind == "sink-inputs" else "source"
    names = {d["index"]: d["name"] for d in _pulse("list", "short", key + "s")}
    clients = sound._client_pids()
    return [{"device": names.get(s[key]), "props": s["properties"]} for s in _pulse("list", kind)
            if clients.get(str(s.get("client"))) == str(pid)
            or s["properties"].get("application.process.id") == str(pid)]


def _until(check):
    """Poll check() until it is true or _WAIT passes; return its last answer."""
    deadline = time.monotonic() + _WAIT
    while not (got := check()) and time.monotonic() < deadline:
        time.sleep(0.1)
    return got


def _openal():
    """The libopenal to test: the one FSO_BIN loads when set, else the system's."""
    if os.environ.get("FSO_BIN"):
        return sound._openal_lib(os.environ["FSO_BIN"], None, os.getcwd())
    for lib in ("/usr/lib64/libopenal.so.1", "/usr/lib/x86_64-linux-gnu/libopenal.so.1"):
        if Path(lib).exists():
            return lib
    pytest.skip("no libopenal found; set FSO_BIN")


def _hold(engine_like, playback, capture, **inherited):
    """Start openal_hold.py and return its process once it holds its devices open."""
    p = engine_like([sys.executable, "-I", str(HOLD), _openal(), playback, capture, "25"],
                    **inherited)
    os.set_blocking(p.stdout.fileno(), False)
    said = []

    def ready():
        said.append(p.stdout.readline() or "")
        return any(line.startswith("ready ") for line in said)
    assert _until(ready), "".join(said)
    return p


def _silence(path: Path) -> str:
    """Write 20 s of silence as a wav file; return its path."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(bytes(2 * 8000 * 20))
    return str(path)


def _linked(pid, kinds=("sink-inputs",)):
    """Wait until every stream of the process has a device, and there is at least one: WirePlumber
    links streams after they appear (QA AT-6, FR-1)."""
    return _until(lambda: all((s := _streams(pid, k)) and all(x["device"] for x in s)
                              for k in kinds))


def test_the_devices_fso_names_are_the_session_sink_and_it_never_falls_back(sink, engine_like):
    name = sound.sink_name(SID)
    p = _hold(engine_like, name, sound.capture_name(SID))
    assert _linked(p.pid, ("sink-inputs", "source-outputs"))
    assert sound.verify_routing(p.pid, SID) == {"sink": name, "streams": 1}
    (play,), (mic,) = _streams(p.pid), _streams(p.pid, "source-outputs")
    assert (play["device"], mic["device"]) == (name, name + ".monitor")
    for s in (play, mic):           # the guards reached the streams, not only the environment
        for guard in ("node.dont-reconnect", "node.dont-fallback", "node.dont-move"):
            assert s["props"].get(guard) == "true", (guard, s["props"])
    # The sink goes away under a playing engine: silence, never the default devices.
    assert sound.remove_sink(sink, SID) is None    # only while the index is still ours
    assert _until(lambda: not [s for s in _streams(p.pid) if s["device"] == name])
    time.sleep(1.0)                 # time for a session manager to move a stream, if it would
    assert p.poll() is None
    for kind in ("sink-inputs", "source-outputs"):
        assert [s["device"] for s in _streams(p.pid, kind) if s["device"]] == []


def test_a_device_named_by_the_program_is_the_session_sink_too(sink, engine_like):
    # FSO opens every listed playback device by name at start (sound/openal.cpp, its EFX check);
    # the pin must hold for another sink's name too (QA WP-2, XA-3).
    other = sound.create_sink("s0fe1ab2e")
    try:
        p = _hold(engine_like, sound.sink_name("s0fe1ab2e"), "-")
        assert _linked(p.pid)
        assert [s["device"] for s in _streams(p.pid)] == [sound.sink_name(SID)]
    finally:
        sound.remove_sink(other, "s0fe1ab2e")


def test_the_default_playback_device_is_the_session_sink_too(sink, engine_like):
    # FSO opens the default device for its version check before it reads the configured name
    # (sound/openal.cpp), and falls back to it on a miss.
    p = _hold(engine_like, "-", "-")
    assert _linked(p.pid)
    assert [s["device"] for s in _streams(p.pid)] == [sound.sink_name(SID)]


@pytest.mark.skipif(not shutil.which("aplay"), reason="needs aplay (alsa-utils)")
def test_an_alsa_child_of_the_engine_plays_into_the_session_sink_or_not_at_all(sink, engine_like,
                                                                               tmp_path):
    # QA AT-1, 2026-12-11: with the PipeWire socket handed over and no pin, this played on the
    # user's default output. An inherited PIPEWIRE_NODE must not redirect it either.
    argv = ["aplay", "-q", "-D", "default", _silence(tmp_path / "silence.wav")]
    p = engine_like(argv, PIPEWIRE_NODE="some-other-sink")
    assert _linked(p.pid)
    assert [s["device"] for s in _streams(p.pid)] == [sound.sink_name(SID)]
    p.kill()
    assert sound.remove_sink(sink, SID) is None    # only while the index is still ours
    late = engine_like(argv)
    try:          # fails, or plays nowhere (QA WP-3): either way on no device
        assert late.wait(timeout=_WAIT) != 0
    except subprocess.TimeoutExpired:
        assert [s["device"] for s in _streams(late.pid) if s["device"]] == []
