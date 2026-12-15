"""sound: a session's own audio output, for `launch --sound`.

The game normally runs with -nosound. With --sound it plays into a null sink of its own on the
user's PulseAudio/PipeWire server: a sink that outputs nowhere, so nothing reaches the speakers,
and whose monitor source a recorder can capture (`ffmpeg -f pulse -i <sink>.monitor`), one
session's audio only. The sink name is fsoh_<root tag>_<session id>; the tag (from the runtime
root) lets `cleanup` tell this root's sinks from another root's on the one shared server.

WHY a null sink on the user's server and not a private sound server: the engine needs the user's
PipeWire (or Pulse) server to talk to, and a second server per session is far more machinery than
one module load that the server removes again on unload. The session keeps its private runtime
folder (envsetup: no desktop D-Bus); the Pulse and PipeWire sockets' paths are given to it in
PULSE_SERVER and PIPEWIRE_REMOTE.

WHY write_device_prefs: FSO does not open OpenAL's default device; it opens playback and capture
devices BY NAME, sorting the configured device first, then the server's default (sound/openal.cpp
find_playback_device, find_capture_device), so PULSE_SINK alone is ignored. Seen 2026-10-15: the
first --sound session opened the user's USB output, and every --sound launch opened and closed
the default capture device (the desk mic). Naming the null sink and its monitor in the engine's
own settings makes it open those. PULSE_SINK stays for anything that opens the default (the
speech daemon the engine starts inside its own scope). ALSOFT_DRIVERS=pipewire,pulse keeps OpenAL
Soft on those two backends, whose device names are the sink descriptions written here (both list
"<sink>" and "Monitor of <sink>", probed 2026-12-11). Any other backend (ALSA, OSS) is never
tried, so a device-name miss stays a refused launch instead of a fallback.

WHY pipewire first: on Fedora 45 (glibc 2.44, systemd 262) OpenAL Soft's Pulse backend does not
start. Probed 2026-12-11: OpenAL Soft (1.23.1 bundled with FSO, 1.24.2 system) logs "Failed to
load libpulse.so.0" and lists no devices, so every --sound launch was refused; yet dlopen of
libpulse succeeds and only leaves "libsystemd.so.0: undefined symbol: keyctl" in dlerror()
(libsystemd's weak references to symbols this glibc does not export). That OpenAL treats the
leftover dlerror() as a failure is the likely mechanism, inferred, not read in its source. The
PipeWire backend loads and lists the sink. Pulse stays second for a machine running plain
PulseAudio.

WHY node.dont-reconnect and node.dont-fallback (PULSE_PROP): when a sink disappears, PipeWire
moves its streams to the default sink (the speakers); with dont-reconnect the engine's stream is
left on no sink, silent, instead (probed 2026-10-15 on the engine: the stream stayed on "none",
the engine kept running, stop took 0.3 s). A stream that names a sink that does not exist is
linked to the default at once (probed: a client naming a missing sink played on the USB output);
dont-fallback makes it fail to open instead. dont-reconnect also makes moving a stream
impossible, so verify_routing cannot repair a stream on the wrong sink: it fails the launch, and
the launch is abandoned.

WHY the pin (target.object, stream.capture.sink and node.dont-move in PIPEWIRE_PROPS): the PipeWire
socket reaches every process the engine starts, not only OpenAL, and a stream that names no
target goes to the default sink. Probed 2026-12-11 (QA AT-1): `aplay -D default` run with the
engine's variables played on the user's default sink. PIPEWIRE_PROPS is applied to every native
stream in the session (OpenAL's, pipewire-alsa's), so pinning the
target there sends playback to the session sink and capture to its monitor (stream.capture.sink)
whatever device the program asked for. Probed: aplay and arecord on "default", OpenAL's default
and named devices (bundled 1.23.1 and system 1.24.2), and pw-play given its own --target all
landed on the session sink or its monitor; with the sink unloaded they failed or went silent.
node.dont-move keeps WirePlumber from replacing the target from its metadata (QA XA-4); it is in
STREAM_PROPS, so Pulse-protocol streams get it through PULSE_PROP too (probed 2026-12-14 with
paplay: all three properties on the stream).
Pulse-protocol clients never read PIPEWIRE_PROPS: PULSE_SINK and PULSE_SOURCE steer their
defaults instead.

WHY ENGINE_ENV_DROP: variables inherited from the user's shell that would send the session's
audio elsewhere: PIPEWIRE_NODE (beat the device OpenAL asked for, probed; with the pin it loses on
PipeWire 1.6 but not on 0.3, QA XA-2), PIPEWIRE_CONFIG_NAME/DIR (a client config can carry stream
rules), PIPEWIRE_AUTOCONNECT (off, a stream is never linked and the launch fails for a reason in
the user's shell), ALSA_CONFIG_PATH and ALSA_CONFIG_DIR (can repoint ALSA's default),
ALSOFT_PULSE_DEFAULT and ALSOFT_CONF (OpenAL Soft reads both, the second naming a config file that
can set its default device; both libraries checked with `strings`, QA WP-4), and SPEECHD_ADDRESS
(FSO's speech would go to the desktop's own speech daemon, outside every guard; QA XA-1/XK-1).
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import paths, release, session
from .errors import EXIT_LAUNCH, HarnessError

PREFIX = "fsoh_"
_PACTL_TIMEOUT = 10
_LOCK_WAIT = 10.0
# Every harness audio client gets these (engine via engine_env; a recorder sets them itself, see
# README "Sound").
STREAM_PROPS = "node.dont-reconnect=true node.dont-fallback=true node.dont-move=true"
# Inherited variables removed from a --sound session's environment (module docstring).
ENGINE_ENV_DROP = ("PIPEWIRE_NODE", "PIPEWIRE_CONFIG_NAME", "PIPEWIRE_CONFIG_DIR",
                   "PIPEWIRE_AUTOCONNECT", "ALSA_CONFIG_PATH", "ALSA_CONFIG_DIR",
                   "ALSOFT_PULSE_DEFAULT", "ALSOFT_CONF", "SPEECHD_ADDRESS")
# Worst cases the MCP server's time budgets include (tests/mcp_check.py checks the sums).
REMOVE_WORST_SEC = _LOCK_WAIT + 2 * _PACTL_TIMEOUT          # remove_sink: lock, list, unload
# create_sink (1), device-name check (ldd + the names child: 2), verify (sinks, sink-inputs,
# clients: 3)
LAUNCH_WORST_SEC = _LOCK_WAIT + 6 * _PACTL_TIMEOUT


class PactlMissing(HarnessError):
    """pactl is not installed: there is no sound server to talk to, so nothing to clean up."""


def _runtime_dir() -> str:
    """Return the user's real runtime folder (where the Pulse socket lives)."""
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def server_address() -> str:
    """Return the local Pulse socket address, used by both pactl and the engine.

    WHY one fixed address and not an inherited PULSE_SERVER: the sink must be created on the same
    server the engine plays to, and an inherited remote PULSE_SERVER would send game audio over
    the network.
    """
    return f"unix:{_runtime_dir()}/pulse/native"


def pipewire_address() -> str:
    """Return the local PipeWire socket path, for the engine's PIPEWIRE_REMOTE.

    WHY: same as server_address. The engine's XDG_RUNTIME_DIR is private, so libpipewire would
    not find the socket on its own; the fixed local path keeps an inherited PIPEWIRE_REMOTE from
    pointing the engine at some other server.
    """
    return f"{_runtime_dir()}/pipewire-0"


def root_tag() -> str:
    """Return a short tag for this runtime root, part of every sink name it creates."""
    return hashlib.sha256(str(paths.runtime_root()).encode()).hexdigest()[:6]


def sink_name(sid: str) -> str:
    """Return the null sink name for session `sid` (its monitor is sink_name + ".monitor")."""
    return f"{PREFIX}{root_tag()}_{sid}"


def capture_name(sid: str) -> str:
    """Return the OpenAL capture-device name of the session sink's monitor (probed 2026-10-15)."""
    return "Monitor of " + sink_name(sid)


def _pactl(*args: str) -> str:
    """Run pactl against server_address() with `args`; return stdout.

    Raises PactlMissing when pactl is not installed, EXIT_LAUNCH with pactl's message otherwise.
    """
    env = dict(os.environ, PULSE_SERVER=server_address())
    try:
        out = subprocess.run(["pactl", *args], capture_output=True, text=True, check=False,
                             timeout=_PACTL_TIMEOUT, env=env)
    except FileNotFoundError as e:
        raise PactlMissing(EXIT_LAUNCH, "pactl is not installed (needed for --sound)",
                           "install pulseaudio-utils, or launch without --sound") from e
    except subprocess.TimeoutExpired as e:
        raise HarnessError(EXIT_LAUNCH, f"pactl {args[0]} did not answer in {_PACTL_TIMEOUT}s",
                           "check the PulseAudio/PipeWire server, or launch without --sound") from e
    if out.returncode != 0:
        raise HarnessError(EXIT_LAUNCH, f"pactl {args[0]} failed: {out.stderr.strip()}",
                           "check the PulseAudio/PipeWire server, or launch without --sound")
    return out.stdout


def _pactl_json(*args: str) -> list[dict]:
    """Run `pactl -f json <args>`; return the list. A reply that is not a JSON list raises
    EXIT_LAUNCH (pactl older than 16 has no -f json)."""
    text = _pactl("-f", "json", *args)
    try:
        data = json.loads(text)
    except ValueError as e:
        raise HarnessError(EXIT_LAUNCH, f"pactl {' '.join(args)} did not return JSON",
                           "--sound needs pactl 16 or newer") from e
    if not isinstance(data, list):
        raise HarnessError(EXIT_LAUNCH, f"pactl {' '.join(args)} returned {type(data).__name__}",
                           "--sound needs pactl 16 or newer")
    return [d for d in data if isinstance(d, dict)]


def sound_lock():
    """Return the lock held around loading and unloading session sinks.

    WHY a user-wide file and not launch.lock: PipeWire hands a freed module index to the next
    module loaded at once, so a check-then-unload must not interleave with any load on the same
    server, from any runtime root; and launch.lock is already held by _start when _abandon calls
    stop, so taking it again there would wait on itself.
    """
    return session.file_lock(Path(_runtime_dir()) / "fso-harness-sound.lock", _LOCK_WAIT)


def create_sink(sid: str) -> int:
    """Load a null sink named sink_name(sid); return its module index (for remove_sink)."""
    name = sink_name(sid)
    with sound_lock():
        out = _pactl("load-module", "module-null-sink", f"sink_name={name}",
                     f"sink_properties=device.description={name}")
    try:
        return int(out.strip())
    except ValueError as e:
        raise HarnessError(EXIT_LAUNCH, f"pactl load-module returned {out.strip()!r}",
                           "launch without --sound") from e


def write_device_prefs(prefs: Path, sid: str) -> None:
    """Append the device settings naming the session's sink to prefs/fs2_open.ini.

    Receives: prefs (the session's private prefs folder), sid. Playback: [Audio] PlaybackDevice
    (read when in-game options are on; a JSON string, OptionsManager) and the legacy [Sound]
    PlaybackDevice (options off). Capture: only the legacy [Sound] CaptureDevice can apply; the
    in-game branch indexes a device list that is still empty at that point (openal.cpp
    find_capture_device). A fresh prefs folder has no mod settings file, so the engine reads all
    of them from fs2_open.ini (osregistry.cpp).
    """
    name = sink_name(sid)
    with open(prefs / "fs2_open.ini", "a", encoding="utf-8") as f:
        f.write(f"\n[Sound]\nPlaybackDevice={name}\nCaptureDevice={capture_name(sid)}\n"
                f"\n[Audio]\nPlaybackDevice=\"{name}\"\n")


def _loader_env(lib_dir: str | None) -> dict:
    """Return this process's environment with the LD_LIBRARY_PATH the engine will have: changed
    only for an unpacked release (lib_dir; release.library_path)."""
    env = dict(os.environ)
    if lib_dir:
        env["LD_LIBRARY_PATH"] = release.library_path(lib_dir, env.get("LD_LIBRARY_PATH"))
    return env


def _openal_lib(binary: str, lib_dir: str | None, cwd: str) -> str:
    """Return the path of the libopenal the engine at `binary` loads, as the dynamic loader
    resolves it (`ldd`: RPATH, LD_LIBRARY_PATH, RUNPATH, then the system paths). Receives lib_dir
    (an unpacked release's library folder, or None) and cwd (the engine's working folder: an empty
    or relative entry in LD_LIBRARY_PATH means that folder, so ldd asked from elsewhere could name
    another library; QA AT-1). Raises EXIT_LAUNCH when it cannot be resolved.

    WHY ldd and not a guess: the build may link a prebuilt OpenAL Soft through its RPATH or the
    system one (lib/OpenAL.cmake), and the check is only worth anything if it lists the same
    library's devices (verified 2026-10-15: build-vk resolves to the copy beside the binary).
    """
    try:
        out = subprocess.run(["ldd", binary], capture_output=True, text=True, check=False,
                             timeout=_PACTL_TIMEOUT, env=_loader_env(lib_dir), cwd=cwd).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HarnessError(EXIT_LAUNCH, f"ldd {binary} failed: {e}",
                           "launch without --sound") from e
    for line in out.splitlines():
        name, _, rest = line.strip().partition(" => ")
        if name.startswith("libopenal.so") and rest.startswith("/"):
            return rest.rsplit(" (", 1)[0]       # the address; the path may hold " (" itself
    raise HarnessError(EXIT_LAUNCH, f"cannot tell which libopenal {binary} loads (ldd)",
                       "launch without --sound")


def check_device_names(binary: str, sid: str, lib_dir: str | None, cwd: str) -> None:
    """Fail unless the engine's OpenAL lists the session sink and its monitor under the names
    write_device_prefs gives the engine.

    WHY before the engine starts: FSO matches a configured device name exactly and, on a miss,
    opens the server default instead (openal.cpp find_playback_device / find_capture_device),
    which is the speakers and the microphone. A name that drifts (another OpenAL Soft, another
    description format) would fail open with no error, so a miss refuses the launch here.
    Runs openal_names.py on the engine's own libopenal with the engine's sound variables and an
    empty HOME (the engine has a private one, so neither reads the user's alsoft.conf); opens
    no device.
    """
    lib = _openal_lib(binary, lib_dir, cwd)
    script = Path(__file__).with_name("openal_names.py")
    with tempfile.TemporaryDirectory(prefix="fsoh-openal-") as home:
        # The runtime folder is a private one here too, so the check also shows that the two
        # socket paths in engine_env work without it (QA CR-8). The loader path is the engine's
        # own (an unpacked release's libraries), so the OpenAL loaded here is the engine's.
        env = session_env(_loader_env(lib_dir), sid)
        env.update(HOME=home, XDG_CONFIG_HOME=home, XDG_RUNTIME_DIR=home)
        try:
            out = subprocess.run([sys.executable, "-I", str(script), lib], env=env, cwd=cwd,
                                 capture_output=True, text=True, check=False,
                                 timeout=_PACTL_TIMEOUT)
            lists = json.loads(out.stdout) if out.returncode == 0 else None
        except (subprocess.TimeoutExpired, ValueError):
            lists = None
    if not isinstance(lists, dict):
        raise HarnessError(EXIT_LAUNCH, "could not list the engine's OpenAL devices",
                           "launch without --sound")
    missing = [n for n, kind in ((sink_name(sid), "playback"), (capture_name(sid), "capture"))
               if n not in (lists.get(kind) or [])]
    if missing:
        raise HarnessError(EXIT_LAUNCH, f"the engine's OpenAL does not list {missing}",
                           "the engine would fall back to the default speakers and microphone; "
                           "launch without --sound")


def _null_sinks() -> dict[int, str]:
    """Return {module index: sink_name} for every module-null-sink on the server."""
    # The text listing, not -f json: PipeWire's JSON module list carries no index (pactl 17.0,
    # probed 2026-10-15), and the index is what unload-module needs. Lines: index TAB name TAB args.
    out = {}
    for line in _pactl("list", "short", "modules").splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or parts[1] != "module-null-sink" or not parts[0].isdigit():
            continue
        args = parts[2].split()
        out[int(parts[0])] = next((a.split("=", 1)[1] for a in args
                                   if a.startswith("sink_name=")), "")
    return out


def remove_sink(module: int, sid: str) -> str | None:
    """Unload the session's sink module, if `module` is still that sink. Returns None, or the
    error message (stop must not fail on it).

    WHY the ownership check: PipeWire hands a freed module index to the next module loaded
    (probed 2026-10-15: unload 536870916, the next load got 536870916). Unloading a stale index
    could remove another session's sink, or one of the user's own modules, so the index is only
    unloaded while it still names sink_name(sid). Gone already = nothing to do. The check and the
    unload run under sound_lock, which every harness sink load also takes.
    """
    try:
        with sound_lock():
            if _null_sinks().get(module) != sink_name(sid):
                return None
            _pactl("unload-module", str(module))
    except HarnessError as e:
        return e.message
    except OSError as e:          # the lock file itself (a missing or unwritable runtime folder)
        return f"sound lock: {e}"
    return None


def engine_env(sid: str) -> dict:
    """Return the variables that route the engine's audio to the session's sink.

    PULSE_SERVER and PIPEWIRE_REMOTE name the sockets because the engine's XDG_RUNTIME_DIR is
    private and no longer leads to them. PULSE_* steer clients that speak the Pulse protocol,
    PIPEWIRE_PROPS the native ones (module docstring). PIPEWIRE_PROPS is SPA-JSON, PipeWire's
    relaxed JSON; the target is quoted, which holds because a sink name never contains a
    quote (it is built from a hex tag and a session id).
    """
    sink = sink_name(sid)
    return {"PULSE_SERVER": server_address(),
            "PULSE_SINK": sink,
            "PULSE_SOURCE": f"{sink}.monitor",
            "PIPEWIRE_REMOTE": pipewire_address(),
            "ALSOFT_DRIVERS": "pipewire,pulse",
            "PULSE_PROP": STREAM_PROPS,
            "PIPEWIRE_PROPS": (f'{{ {STREAM_PROPS} '
                               f'stream.capture.sink=true target.object="{sink}" }}')}


def session_env(env: dict, sid: str) -> dict:
    """Return a copy of `env` for a --sound session: without ENGINE_ENV_DROP, with engine_env.

    Used for the engine (runner) and for the device-name check, so both see the same devices.
    """
    out = {k: v for k, v in env.items() if k not in ENGINE_ENV_DROP}
    out.update(engine_env(sid))
    return out


def _sinks() -> dict[int, str]:
    """Return {sink index: sink name} from the server."""
    return {s["index"]: s.get("name", "") for s in _pactl_json("list", "short", "sinks")
            if "index" in s}


def _client_pids() -> dict[str, str]:
    """Return {client index as a string: its pid as a string} for every client of the server.

    The pid is pipewire.sec.pid only: PipeWire's docs (pw_keys, PW_KEY_SEC_PID) say the protocol
    sets it from trusted sources as a read-only property, while a client's application.process.id
    is whatever the client says. A client without sec.pid is left out, so its streams match no
    engine; when the engine has no other stream, the routing check then fails closed.
    """
    out = {}
    for c in _pactl_json("list", "clients"):
        props = c.get("properties") or {}
        pid = props.get("pipewire.sec.pid")
        if "index" in c and pid is not None:
            out[str(c["index"])] = str(pid)
    return out


def streams_of(pid: int) -> list[dict]:
    """Return the playback streams of process `pid`: [{"index", "sink"}], sink as a name.

    WHY the client lookup: a stream from OpenAL's Pulse backend carries application.process.id
    itself, but a native PipeWire stream (OpenAL's PipeWire backend) carries no pid; its pid is
    on the client that owns it (seen 2026-12-11: the engine's stream had none, so every --sound
    launch failed "opened no audio stream" while the stream sat on the right sink).
    WHY the stream's own pid first and not sec.pid for all: a Pulse-protocol client's sec.pid is
    pipewire-pulse's, the server it talks through (probed 2026-12-11 with paplay), so sec.pid
    first would attribute every Pulse-backend engine stream to that server and refuse the launch.
    """
    names = _sinks()
    clients = None                          # fetched once, only if some stream needs it
    found = []
    for si in _pactl_json("list", "sink-inputs"):
        props = si.get("properties") or {}
        owner = props.get("application.process.id")
        if owner is None:
            if clients is None:
                clients = _client_pids()
            owner = clients.get(str(si.get("client")))
        if str(owner) == str(pid) and "index" in si:
            sink = si.get("sink")
            found.append({"index": si["index"], "sink": names.get(sink, str(sink))})
    return found


def verify_routing(pid: int, sid: str) -> dict:
    """Check that the engine plays into its own sink; returns {"sink", "streams": n}.

    Raises EXIT_LAUNCH when the engine has no stream at all (it cannot be recorded) or any
    stream is on another sink (it may be playing on the speakers; with node.dont-reconnect it
    cannot be moved). The caller abandons the launch, which stops the engine.
    """
    want = sink_name(sid)
    streams = streams_of(pid)
    if not streams:
        raise HarnessError(EXIT_LAUNCH, f"the engine (pid {pid}) opened no audio stream",
                           "check that pactl and the engine talk to the same sound server")
    wrong = [s for s in streams if s["sink"] != want]
    if wrong:
        raise HarnessError(EXIT_LAUNCH,
                           f"audio stream(s) on {sorted({s['sink'] for s in wrong})}, not {want}",
                           "the session was stopped; the engine did not open the device "
                           "named in its prefs")
    return {"sink": want, "streams": len(streams)}


def _recorded_sinks() -> set[str]:
    """Return the names of sinks whose monitor has a capture stream (a recorder) attached."""
    sources = {s["index"]: s.get("name", "") for s in _pactl_json("list", "short", "sources")
               if "index" in s}
    return {sources.get(o.get("source", -1), "").removesuffix(".monitor")
            for o in _pactl_json("list", "short", "source-outputs")}


def orphan_sinks(live_ids: set[str]) -> tuple[list[tuple[int, str]], list[str]]:
    """Return (orphans, kept): this runtime root's sinks whose session id is not in live_ids,
    as (module index, sink name); and the names of such sinks kept because a recorder is still
    capturing their monitor (unloading moves that capture onto the desktop's audio, probed
    2026-10-15). Sinks of other runtime roots are never returned: their own cleanup owns them.
    """
    mine = f"{PREFIX}{root_tag()}_"
    candidates = [(index, name) for index, name in _null_sinks().items()
                  if name.startswith(mine) and name[len(mine):] not in live_ids]
    if not candidates:
        return [], []
    recorded = _recorded_sinks()
    return ([c for c in candidates if c[1] not in recorded],
            [name for _, name in candidates if name in recorded])
