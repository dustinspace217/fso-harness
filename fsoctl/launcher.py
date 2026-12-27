"""launch / status / stop / list / cleanup.

A launch: create the session, install the bridge, hand the bridge its startup switches, start the
runner in a named scope, wait (bounded) for the bridge heartbeat (game) or the window (qtFRED),
then check which renderer really came up and fail loudly on a Vulkan request that did not get
Vulkan.
"""
import contextlib
import argparse
import errno
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import (bridge_install, channel, display, features, match, paths, platform, release,
               renderer, sandbox, session, sound, update, xwin)
from .cli import VERSION, register
from .errors import (EXIT_ENGINE, EXIT_LAUNCH, EXIT_NOT_FOUND, EXIT_REFUSED, EXIT_TIMEOUT,
                     EXIT_USAGE, HarnessError)
from .platform import procs, safefs, scope

DEFAULT_MAX_SESSIONS = 3
SEED_MAX = 2_147_483_647    # the engine reads -seed as an int (cmdline.cpp, AT_INT) and needs > 0
OBSERVE_LEVEL = 1           # switches["observe"]: which observation commands the bridge has
STALE_SEC = 5.0         # contract C3: a heartbeat older than this is stale
_LOCK_WAIT = 60.0       # seconds to wait for launch.lock (held for one install + scope start)
_STARTING_GRACE = 120.0  # cleanup leaves a "starting" record alone this long (see _removable)
AUTO_CLEAN_AGE = 86400.0   # each launch deletes finished runs older than a day (_auto_cleanup)
# A crashed run's record and logs stay a week for crash_report; bounded so nothing grows forever.
AUTO_CLEAN_CRASHED_AGE = 7 * 86400.0
# Extra engine arguments the caller may not pass (contract C10), see _check_extra_args.
_HARNESS_ONLY_ARGS = ("-portable_mode", "-mod", "-start_mission", "-pilot",
                      # The engine's own campaign flag (cmdline.cpp): --campaign is the checked
                      # way in, and the bridge's handoff records follow only that (QA XFN-6).
                      "-campaign",
                      # Multiplayer flags (QA SA-2): from an ordinary session they would start a
                      # server or host on the REAL network; --match/--role is the only way in.
                      "-standalone", "-startgame", "-connect", "-port", "-gamename", "-closed",
                      "-almission", "-gateway_ip")
# Flags that make the engine write a file into its working folder (fopen with a relative name):
# -output_* (sexps.html, scripting.*), -profile_write_file (profiling.csv), -get_flags
# (flags.lch, cmdline.cpp:1517), -controlconfig_tbl (controlconfigdefaults.tbl,
# controlsconfigcommon.cpp:2021). Lower case: the checks compare arg.lower().
_OUTPUT_ARGS = ("-output_", "-profile_write_file", "-get_flags", "-controlconfig_tbl")
_SIDE_FOLDERS = ("shadows", "fred-missions")
_SIDE_MIN_AGE = 3600.0   # side folders are never removed younger than this (cleanup, R4)
# How long stop() waits for the runner to finish after asking it to: the runner gives the engine
# up to runner._REAP_TIMEOUT (20 s) to quit, then ends Xvfb; 5 s on top for that and its record.
_RUNNER_EXIT_WAIT = 25.0
# Seconds between the runner's own deadline (runtime_sec) and the scope's RuntimeMaxSec: covers
# the runner's worst-case reap (20 s polite + 20 s after SIGKILL) and ending Xvfb.
RUNTIME_BACKSTOP_SEC = 60
_RUNNER_POLL = 0.1
_SIDE_NAME = re.compile(r"^[0-9a-f]{8}$")   # token_hex(4), how fred/docs/frame_stats name them
_SWITCH_NAMES = ("skip_movies", "pilot_mode", "pilot_name", "dismiss_popups",
                 "skip_command_briefing", "skip_briefing", "noninteractive",
                 "pilot_multi", "multi_role", "multi_launch", "multi_mission", "wait_for_players",
                 "campaign")
ROLES = ("standalone", "host", "client")
DEFAULT_GAME_PORT = 7808                      # DEFAULT_GAME_PORT in the engine's psnet2.h
DEFAULT_WEB_PORT = 8080                       # webapiPort in the engine's multi_options.h


@dataclass
class LaunchRequest:
    """Everything `launch` needs, as one value (CLI, MCP and tests all build these)."""
    binary: str
    mission: str | None = None
    mods: list[str] = field(default_factory=list)
    renderer: str = "opengl"
    # "auto" | "xvfb" | "weston" (fsoctl.display): auto takes Weston on the GPU when it can run.
    display: str = "auto"
    width: int = 1280
    height: int = 720
    skip_movies: bool = False
    pilot_mode: str = "chooser"          # "chooser" | "existing" | "create"
    pilot_name: str = "HarnessPilot"
    pilot_source: str | None = None      # a data/players folder to copy the pilot from
    dismiss_popups: bool = False
    skip_command_briefing: bool = False
    skip_briefing: bool = False
    noninteractive: bool = True
    allow_eval: bool = False
    extra_args: list[str] = field(default_factory=list)
    kind: str = "game"                   # "game" | "qtfred"
    runtime_sec: int = 1800
    ready_timeout: float = 240.0
    cwd: str | None = None               # working folder; None = FS2PATH (see shadowdir)
    match: str | None = None             # a `fsoctl match create` id; required with role
    role: str | None = None              # one of ROLES
    port: int | None = None              # local UDP port; None = next free in the match
    connect: str | None = None           # client: server IP:PORT; None = the match's live server
    game_name: str | None = None         # host/standalone: shown in the join list; None = match id
    closed: bool = False                 # host: -closed
    # The session that carries --mission: hold host setup until this many players (itself
    # included, a standalone and observers not) are in, then start (issues #90, #108). None: do
    # not wait. Also the bridge's switch of that name.
    wait_for_players: int | None = None
    network: str | None = None           # one of NETWORKS; None = not given (resolve_network)
    sound: bool = False                  # play audio into the session's own sink (sound.py)
    visible: bool = False                # Windows: run on the user's desktop, not a hidden one
    renderdoc: bool = False              # attach RenderDoc's Vulkan layer (pixels.py)
    # The engine's -seed. None picks a random one for this run (recorded, so replay and compare
    # can reuse it); 0 passes no -seed (the engine seeds from the clock). Ignored by multiplayer
    # sessions and qtFRED: the engine seeds a netgame from the netgame itself.
    seed: int | None = None
    # A campaign file (e.g. "FreeSpace2.fc2", issue #68): the bridge loads it at the main hall and
    # starts its current mission, as the ready room's Continue does. Takes the place of --mission.
    campaign: str | None = None

    @property
    def pilot_multi(self) -> bool:
        """Multiplayer roles create multiplayer pilots (a single-player pilot cannot join)."""
        return self.role in ("host", "client")

    @property
    def multi_role(self) -> str | None:
        """What the bridge needs to know: it posts the join-screen events only for clients."""
        return self.role

    @property
    def multi_mission(self) -> str | None:
        """The mission file this session's bridge picks on host setup, or None: a CLIENT that
        carries the match's mission, once the standalone has made it the game's host (issue
        #89), and a HOST that waits for players (-almission starts its mission at once, before
        anyone can join; issue #90).
        WHY not -almission, as the host gets: that flag sets Cmdline_start_netgame
        (cmdline.cpp), which the join screen checks before -connect (multiui.cpp), so the client
        started a game of its own and the standalone stayed idle with no player and no mission.
        The bridge's host-setup hook does what a player there would: pick, then commit."""
        picks = self.role == "client" or (self.role == "host" and self.wait_for_players is not None)
        if not picks or not self.mission:
            return None
        return self.mission if self.mission.lower().endswith(".fs2") else self.mission + ".fs2"

    @property
    def multi_launch(self) -> bool:
        """Only the session given --mission (the intended host) presses Launch on the sync screen
        (QA SL-3); every other client would otherwise press it too."""
        return self.role in ("host", "client") and bool(self.mission)


def _qtfred_mission_path(sess: session.Session) -> str:
    """Resolve a mission name to the absolute path qtFRED needs (it crashes on relative paths)."""
    if not sess.mission or sess.mission.startswith("/"):
        return sess.mission or ""
    fs2 = Path(sess.fs2path)
    for mod in sess.mods:
        cand = fs2 / mod / "data" / "missions" / sess.mission
        if cand.exists():
            return str(cand)
    return str(fs2 / "data" / "missions" / sess.mission)


def engine_command(sess: session.Session) -> list[str]:
    """Return the start of the engine's command line: the binary, or for an unpacked release what
    its AppRun would run (release.py).

    env sets the library folder and execs the engine, so the process keeps its pid, as with the
    script. WHY env and not the runner's environment: for a sandbox session that environment also
    reaches prlimit, keyctl and bwrap on the host, and a build nobody vouched for could have its own
    libraries loaded there (scope audit of issue #17). The script also keeps what the caller had in
    LD_LIBRARY_PATH; in a sandbox there is nothing to keep (its environment starts empty).
    """
    if sess.lib_dir is None:
        return [sess.binary]
    kept = None if sess.network == "sandbox" else os.environ.get("LD_LIBRARY_PATH")
    return ["/usr/bin/env", f"LD_LIBRARY_PATH={release.library_path(sess.lib_dir, kept)}",
            sess.engine]


def _qtfred_argv(sess: session.Session) -> list[str]:
    """Return qtFRED's command line. -noninteractive keeps warning boxes from blocking startup."""
    argv = engine_command(sess)
    if sess.mods:
        argv += ["-mod", ",".join(sess.mods)]
    if sess.mission:
        argv += ["-start_mission", _qtfred_mission_path(sess)]
    return [*argv, "-nosound", "-nomovies", "-noninteractive", *sess.extra_args]


def build_argv(sess: session.Session) -> list[str]:
    """Return the engine or qtFRED command line for a session."""
    if sess.kind == "qtfred":
        return _qtfred_argv(sess)
    sw = sess.switches
    argv = [*engine_command(sess), "-mod", ",".join([paths.BRIDGE_MOD, *sess.mods])]
    if not sess.sound:
        argv.append("-nosound")
    if sess.role != "standalone":
        # The standalone has no window (stand_gui-unix.cpp); everything else draws into Xvfb.
        argv += ["-window", "-res", f"{sess.width}x{sess.height}", "-no_unfocused_pause"]
    if sw.get("noninteractive", True):
        argv.append("-noninteractive")
    if sw.get("skip_movies"):
        argv.append("-nomovies")
    if sw.get("pilot_mode") == "existing":
        argv += ["-pilot", sw.get("pilot_name", "HarnessPilot")]
    if sess.role is None and sess.mission:
        argv += ["-start_mission", sess.mission]
    if sess.role is None and sw.get("seed"):
        argv += ["-seed", str(sw["seed"])]
    if sess.role is not None:
        argv += _multi_argv(sess)
    elif sess.network == "real" and sess.port:
        argv += ["-port", str(sess.port)]
    if sess.renderer == "vulkan":
        argv.append("-vulkan")
    return argv + sess.extra_args


def _multi_argv(sess: session.Session) -> list[str]:
    """Return the role's engine flags (spec section 4; cmdline.cpp:210-303, 429)."""
    name = sess.game_name or sess.match
    out = ["-port", str(sess.port)]
    if sess.role == "standalone":
        out.insert(0, "-standalone")
    elif sess.role == "host":
        out += ["-startgame", "-gamename", name]
        if sess.closed:
            out.append("-closed")
    else:
        out += ["-connect", sess.connect]
    if sess.mission and sess.role == "host" and not sess.switches.get("multi_mission"):
        # -almission takes the mission NAME; the engine adds .fs2 (multi_create_game_do,
        # multiui.cpp). The host consumes it and starts the mission with no human. Never
        # for a client: the flag makes it start a game of its own in place of joining (issue
        # #89); the client's bridge picks the mission on host setup (multi_mission), as does a
        # host's that waits for players (issue #90).
        name = sess.mission[:-4] if sess.mission.lower().endswith(".fs2") else sess.mission
        out += ["-almission", name]
    return out


_PORT_TRIES = 64     # candidate ports host_port / web_port test before giving up


def _socket_listing(argv: list[str]) -> subprocess.CompletedProcess:
    """Run the socket listing for port_free on Windows; EXIT_LAUNCH when it cannot be had.

    WHY not the lookup's own way of running it (QA Plan B, CR-4 / ST-9): that one answers
    "no owners" when the listing fails. For "does my engine hold this port" that is the
    careful answer. Here it would read as "every port is free", and every session would be
    handed the same port. Decoded with errors="replace": the listing's headers may be in
    the system's language and in another code page (not run on a non-English Windows), and
    for UDP rows only digits and the protocol column are read (a TCP row is still matched by
    the English word LISTENING: DEF-XB-16).
    """
    try:
        r = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=10,
                           check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HarnessError(EXIT_LAUNCH, f"cannot list the machine's sockets ({argv[0]}: {e})",
                           "a port cannot be tested without the listing; run "
                           f"`{' '.join(argv)}` yourself to see what is wrong") from e
    if r.returncode != 0:
        raise HarnessError(EXIT_LAUNCH, f"cannot list the machine's sockets ({argv[0]} exited "
                           f"{r.returncode})", "a port cannot be tested without the listing; "
                           f"run `{' '.join(argv)}` yourself to see what is wrong")
    return r


def port_free(proto: str, port: int) -> bool:
    """True when this host would let the engine bind `port` now ("udp" or "tcp").

    UDP is tested the way the engine binds its game socket: IPv6 dual stack on [::], no
    SO_REUSEADDR (psnet2.cpp psnet_set_socket_options / psnet_init_socket). TCP the way the web
    panel's mongoose binds: IPv4 on 0.0.0.0 with SO_REUSEADDR (mongoose.c set_ports_option;
    USE_IPV6 is not defined in FSO's build). WHY a test bind and not only the records: the
    records know this runtime root's sessions only, and a stock game, another runtime root or
    any program on the port leaves the engine with networking off or no panel (both carry on
    after a failed bind) while the readiness check could mistake that program for it (QA CR-1,
    SL-1, CR-2). The socket is closed at once; the launch lock keeps launches in one runtime root
    from racing for it, but another root or another program still can (for a standalone the
    readiness owner check, engine_holds, catches that).
    Raises EXIT_LAUNCH on any failure other than "address in use".

    On Windows nothing is bound: the port counts as free when no process holds it in the
    socket table, in either address family (procs.socket_owner_pids, `netstat`). WHY: a
    program that binds a UDP port on every address makes Windows Firewall add a rule for it
    and ask the user whether to allow it. Measured in the VM on 2026-11-16 (probe-results
    section 23): the rule for python.exe appeared one second after the first session was
    created and the question was on the desktop; the same bind from a program with no rule
    added one at once. A session must never put a window in front of the user. What the
    lookup cannot see is a port Windows would refuse for another reason; the engine then
    starts without networking and _check_game_port says so. (The engine's own bind gets a
    rule once per engine file, as the stock game's does; the harness adds no firewall rule
    to prevent it.)
    """
    if platform.NAME == "windows":
        return not procs.socket_owner_pids(proto, port, run=_socket_listing)
    if proto == "udp":
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            # No IPv6 on this host: the engine creates only an IPv6 socket and runs with
            # networking off (psnet2.cpp psnet_init_socket), whatever port it is given, so no
            # choice of port matters here (plan A QA XFA-5).
            return True
        addr: tuple = ("::", port)
    else:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        addr = ("0.0.0.0", port)
    with sock:
        try:
            sock.bind(addr)
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                return False
            raise HarnessError(EXIT_LAUNCH, f"cannot test {proto} port {port}: {e}",
                               "check the host's network setup") from e
    return True


def _host_game_port(s: session.Session) -> int | None:
    """Return the UDP port a session's engine binds on the HOST, or None (a private session or a
    private-match session binds inside its own namespace; qtFRED binds nothing).

    A record from before Task 1 has a real-network game session with no port: its engine bound
    the default 7808 (QA CR-6/SL-3), and so did a pre-2026-10-13 record whose network is None.
    """
    if s.kind != "game":
        return None
    if s.network == "real" or (s.network is None and not s.match):
        return s.port or DEFAULT_GAME_PORT
    return None


def host_port(wanted: int | None) -> int:
    """Return the UDP game port for a new session on the real network: `wanted` if no live
    real-network session holds it and the host would let the engine bind it (EXIT_USAGE
    otherwise), else the first such port from DEFAULT_GAME_PORT up (EXIT_LAUNCH after
    _PORT_TRIES candidates).

    WHY a port per session: the engine binds its game port on every interface at startup, and
    when the bind fails it logs and carries on with networking off rather than exiting
    (psnet2.cpp), so a second session on 7808 would run with a silently dead network. Sessions
    in real matches count too (their engines bind on the host as well); private sessions and
    private-match sessions do not: their ports live in their own namespaces.
    """
    used = {_host_game_port(s) for s in session.list_sessions() if not _gone(s)}
    if wanted is not None:
        if wanted in used:
            raise HarnessError(EXIT_USAGE, f"port {wanted} is already used by another session",
                               "leave --port unset to take the next free one")
        if not port_free("udp", wanted):
            raise HarnessError(EXIT_USAGE, f"port {wanted} is held by another program on this "
                               "host", "leave --port unset to take the next free one")
        return wanted
    for port in range(DEFAULT_GAME_PORT, DEFAULT_GAME_PORT + _PORT_TRIES):
        if port not in used and port_free("udp", port):
            return port
    raise HarnessError(EXIT_LAUNCH, f"no free UDP game port in {DEFAULT_GAME_PORT}.."
                       f"{DEFAULT_GAME_PORT + _PORT_TRIES - 1}", "stop some sessions or games")


def web_port() -> int:
    """Return the web panel's TCP port for a new standalone on the real network: the first port
    from DEFAULT_WEB_PORT up that no live real-network standalone holds and the host would let
    the panel bind (port_free), EXIT_LAUNCH after _PORT_TRIES candidates. A private standalone's
    panel lives in its namespace, so it is not counted (it always gets DEFAULT_WEB_PORT). A
    program that takes the port between this test and the engine's bind still wins; launch then
    reports no panel (web_panel_up).
    """
    used = {s.web_port for s in session.list_sessions()
            if s.web_port and s.network == "real" and not _gone(s)}
    for port in range(DEFAULT_WEB_PORT, DEFAULT_WEB_PORT + _PORT_TRIES):
        if port not in used and port_free("tcp", port):
            return port
    raise HarnessError(EXIT_LAUNCH, f"no free TCP web panel port in {DEFAULT_WEB_PORT}.."
                       f"{DEFAULT_WEB_PORT + _PORT_TRIES - 1}", "stop some standalones")


def web_login() -> tuple[str, str]:
    """Return a fresh (user, password) for a standalone's web panel.

    WHY random and per session: the engine's default login is admin/admin (multi_options.h), and
    on the real network the panel is on the LAN; its API can kick players and change the server.
    The values hold only [A-Za-z0-9_-]: multi.cfg takes the rest of the line as the value,
    trimmed (multi_options.cpp NEXT_TOKEN), so a newline or leading/trailing whitespace would
    change it.
    """
    return f"fsoh-{secrets.token_hex(3)}", secrets.token_urlsafe(18)


def web_panel(sess: session.Session) -> dict | None:
    """Return {port, user, password} for a standalone, None for every other session."""
    if sess.web_port is None:
        return None
    return {"port": sess.web_port, "user": sess.web_user, "password": sess.web_password}


_CFG_LINE_MAX = 511          # the engine reads multi.cfg lines into a 512-byte buffer
_CGI_SUFFIXES = (".cgi", ".pl", ".php")   # mongoose's default cgi_pattern (mongoose.c)


def _check_web_root(web_root: str | None) -> None:
    """Refuse (EXIT_LAUNCH) a web root the engine would not use exactly as given.

    - It must be one line: no newline or carriage return (the engine's line reader drops "\r").
    - Its `+webui_root` line must fit the engine's 512-byte line buffer (multi_options.cpp
      cfgets(str, 512)): a longer one is cut, and a cut can land on the session's run folder,
      whose session.json holds the login (plan A QA XFA-2).
    - No folder on its path may end in .cgi, .pl or .php: when a URL names no file, mongoose
      walks back over the WHOLE path, the root included, looking for a CGI script
      (convert_uri_to_file_name), so such a folder above the root would be served or run with
      no login (plan A QA XFA-1).
    """
    if not web_root or "\n" in web_root or "\r" in web_root:
        raise HarnessError(EXIT_LAUNCH, "a web panel needs a one-line document root",
                           "this is a harness bug; report it")
    if len(f"+webui_root {web_root}".encode()) > _CFG_LINE_MAX - 1:
        raise HarnessError(EXIT_LAUNCH, f"the runtime folder path is too long for the engine's "
                           f"config line ({len(web_root)} characters)",
                           "set FSO_HARNESS_RUNTIME to a shorter folder")
    bad = [part for part in Path(web_root).parts if part.lower().endswith(_CGI_SUFFIXES)]
    if bad:
        raise HarnessError(EXIT_LAUNCH, f"the runtime folder path has a folder named {bad[0]!r}, "
                           "which the engine's web server would treat as a script",
                           "set FSO_HARNESS_RUNTIME to a path with no .cgi/.pl/.php folder")


def multi_cfg_text(game_name: str, port: int | None, user: str | None,
                   password: str | None, web_root: str | None = None) -> str:
    """Return a match session's multi.cfg: its name and, for a standalone (port given), its web
    panel's port, login and document root; never +pxo. Only the standalone starts the panel
    (multi_options.cpp: std_configLoaded runs when Is_standalone), so other roles get no web
    lines. Raises EXIT_LAUNCH for a panel without a root, or a root holding a newline.

    WHY the root is required (QA SA-1, measured 2026-10-17): with no +webui_root the engine hands
    mongoose an EMPTY document root (multi_options.h webuiRootDirectory = ""), and mongoose builds
    each file path as root + URL (mongoose.c convert_uri_to_file_name), so GET /etc/ listed the
    real /etc with no login: the login guards only /api/1/... (stand_gui-unix.cpp). An empty
    folder as the root leaves nothing to serve, run or list.
    """
    text = f"+name {game_name}\n"
    if port is not None:
        _check_web_root(web_root)
        text += (f"+webapi_server_port {port}\n+webapi_username {user}\n"
                 f"+webapi_password {password}\n+webui_root {web_root}\n")
    return text


def assign_port(mid: str, wanted: int | None) -> int:
    """Return the local port for a new session in match `mid`: `wanted` if free there, else the
    first free port from DEFAULT_GAME_PORT up. Every engine binds [::]:<port>, so two sessions in
    one namespace cannot share a port (probe-results 21.2; plan Review Focus 1). A real match has
    no namespace: its sessions share the host with every other real-network session, so the
    host-wide rule applies (host_port)."""
    if match.load(mid).network == "real":
        return host_port(wanted)
    # Live scopes only (the cap's predicate): a stopped server's port is free again, otherwise a
    # relaunched server moves to 7809 while clients still default to 7808 (QA SL-1/CR-7/TA-3).
    used = {s.port for s in sessions_in_match(mid) if s.port and not scope.is_gone(s.scope)}
    if wanted is not None:
        if wanted in used:
            raise HarnessError(EXIT_USAGE, f"port {wanted} is already used in match {mid}",
                               "leave --port unset to take the next free one")
        return wanted
    port = DEFAULT_GAME_PORT
    while port in used:          # bounded: `used` holds at most one port per live session
        port += 1
    return port


def default_connect(mid: str) -> str:
    """Return the address a client joins by default: the match's live standalone or host, else
    the default port (QA CR-6/SL-1: the docs promised "the match's server"; the code had a
    constant). A real match with no live server is refused (EXIT_USAGE): its server's port is
    not known in advance, and 7808 on the host may be another match's server or a real game."""
    for s in sessions_in_match(mid):
        if s.role in ("standalone", "host") and s.port and not scope.is_gone(s.scope):
            return f"127.0.0.1:{s.port}"
    if match.load(mid).network == "real":
        raise HarnessError(EXIT_USAGE, f"match {mid} has no running server to join",
                           "launch its standalone or host first, or pass --connect IP:PORT")
    return f"127.0.0.1:{DEFAULT_GAME_PORT}"


# unit -> (monotonic time of the last systemd check, scope was active). Lives for one fsoctl
# process only (fsoctl is a short-lived command); it exists for polling loops such as
# Channel.send's 50 ms liveness check. Capped so a long-lived importer cannot grow it unbounded.
_scope_seen: dict[str, tuple[float, bool]] = {}
_SCOPE_RECHECK = 1.0      # seconds between systemd checks of one scope
_SCOPE_SEEN_MAX = 256


def _scope_active_cached(unit: str) -> bool:
    """Return scope.is_active(unit), asking systemd at most once per _SCOPE_RECHECK seconds."""
    now = time.monotonic()
    seen = _scope_seen.get(unit)
    if seen and now - seen[0] < _SCOPE_RECHECK:
        return seen[1]
    if len(_scope_seen) >= _SCOPE_SEEN_MAX:
        _scope_seen.clear()
    active = scope.is_active(unit)
    _scope_seen[unit] = (now, active)
    return active


def _known_alive(pid: int | None, start: int | None) -> bool:
    """True when a recorded process is known to run still: a process has its pid, has not
    ended, and started at the recorded time. False without a recorded start time (every
    Linux record): there the process group's own answer is complete.

    WHY "has not ended" is asked separately: while anyone holds a handle to it, an ended
    Windows process can still be opened and still answers with its start time
    (tests/winlive/test_procs_live.py holds Windows to that)."""
    return bool(pid and start is not None and procs.pid_alive(pid)
                and procs.pid_start(pid) == start)


def _known_gone(pid: int | None, start: int | None) -> bool:
    """True only when it is known that a recorded process no longer runs: no process has
    its pid, or the process that has it now started at another time (the pid was reused).
    False when no process is recorded and when the OS will not say: a lookup that failed
    is never read as "gone" (a session started at another privilege level may fail every
    lookup; whether it does was not measured)."""
    if not pid:
        return False
    if procs.pid_ended(pid):
        return True
    started = procs.pid_start(pid)
    return started is not None and start is not None and started != start


def _runner_known_alive(sess: session.Session) -> bool:
    """True when the session's recorded runner is known to run still (_known_alive)."""
    return _known_alive(sess.runner_pid, sess.runner_start)


def _engine_known_alive(sess: session.Session) -> bool:
    """True when the session's recorded engine is known to run still (_known_alive)."""
    return _known_alive(sess.engine_pid, sess.engine_start)


def _runs_out_of_sight(sess: session.Session) -> bool:
    """True when the session runs where this login cannot see it: its process group is not
    found here, yet its recorded runner or engine is known alive (a session of another
    Windows login).

    WHY the group is asked first (round-2 STF-1): "a recorded process is alive and the
    session is not" is also true in the session's own login: for the half second in which
    the runner outlives an engine that exited or crashed, while a session starts, and for
    as long as a runner is stuck. There the group is visible; the session is over or
    starting, and the caller must get the ordinary answer (a crash report, its report).
    Where groups are seen from every login this is never true and the record is not asked
    (round-2 TAF-11)."""
    return (platform.GROUPS_PER_LOGIN and scope.is_gone(sess.scope)
            and (_runner_known_alive(sess) or _engine_known_alive(sess)))


def _gone(sess: session.Session) -> bool:
    """True once nothing of the session runs, as far as that can be known: its process
    group is gone, and what the record says of its runner and engine agrees.

    WHY more than the group (QA Plan B, ST-4 / TA-12): on Windows a job's name is known
    only inside the Windows login that made it. Asked from another login (ssh, a service),
    a live session's group is "not found", which read as gone: cleanup would delete what
    it could of a live session's folder, its record included, and the session would not
    count against the session cap or keep its port. The runner's and the engine's pid and
    start time are in the record and can be asked about from any login of the same account
    (measured in the VM, 2026-11-17, for the runner: from an ssh login the desktop
    session's job was not found, its runner's start time was read, and `cleanup
    --older-than 0` left the session alone).

    The rule, where start times are recorded (Windows). A record with no end yet is gone
    only when its runner AND its engine are KNOWN gone (_known_gone): "not known alive" is
    not enough (cross-family review XFA-1, read in the code: a runner that cannot be asked
    about, or an engine that outlived its runner, would lose its record to a cleanup from
    another login; with this rule the second case was run in the VM and the record stayed). A
    record that has its end (the runner wrote it after the engine was over) is gone unless
    one of the two is known to run still, so a lookup that fails cannot keep an ended
    session's folder for good. The cost of the first half: an unended record whose pid now
    belongs to a process that cannot be asked about stays until that process ends.

    Where a group's name is seen from every login (Linux), and for a record without start
    times, this is the group's answer alone, as before: the record is not asked, whatever
    it holds (round-2 SAF-1). On Windows the record is still asked in the caller's own
    login, where the group's answer would be enough; DEF-XB-24 has what that costs.
    """
    if not scope.is_gone(sess.scope):
        return False
    if not platform.GROUPS_PER_LOGIN or sess.runner_start is None:
        return True
    if sess.status not in ("starting", "running"):
        return not (_runner_known_alive(sess) or _engine_known_alive(sess))
    return _runner_known_gone(sess) and (not sess.engine_pid
                                         or _known_gone(sess.engine_pid, sess.engine_start))


def alive(sess: session.Session) -> bool:
    """Return True while the session's engine process exists and its scope is active.

    The pid check runs first and spawns nothing; systemd is asked only when the pid exists, and
    at most once a second per session (QA CR-13: polling loops call this every 50 ms, and each
    call used to spawn `systemctl`). A dead engine pid answers False at once, uncached.
    """
    if not sess.engine_pid or not procs.pid_alive(sess.engine_pid):
        return False
    return _scope_active_cached(sess.scope)


def _is_live(s: session.Session) -> bool:
    """True while a session is alive, or still starting inside an active scope."""
    if s.status == "starting":
        return scope.is_active(s.scope)
    return alive(s)


def _alive_or_starting(sid: str) -> bool:
    """True while a session is still starting inside a live scope, or is alive."""
    return _is_live(session.load(sid))


def check_capacity() -> list[session.Session]:
    """Refuse a new launch when the concurrent-session cap is reached or the machine is short of
    available RAM (scope.room_for_engine); return the live sessions.

    Counts every session whose scope is not fully gone: starting, running, or still stopping
    ("deactivating" scopes still hold their engine and Xvfb; QA SL-1, Y-6). Call it under
    launch.lock, as _start() does; otherwise two launches can both pass it.
    """
    cap = int(os.environ.get("FSO_HARNESS_MAX_SESSIONS", DEFAULT_MAX_SESSIONS))
    live = [s for s in session.list_sessions() if not _gone(s)]
    if len(live) >= cap:
        raise HarnessError(EXIT_REFUSED, f"{len(live)} sessions already running (cap {cap})",
                           "stop one with `fsoctl stop <id>` or raise FSO_HARNESS_MAX_SESSIONS")
    reason = scope.room_for_engine()
    if reason:
        raise HarnessError(EXIT_REFUSED, f"no memory room for another engine: {reason}",
                           "close other programs or sessions (`fsoctl stop <id>`) and launch again")
    return live


def _pilot_files(src: Path, name: str) -> dict[str, bytes] | None:
    """Return {file name: contents} of one pilot's files (NAME.json, NAME.*.csg) in `src`.

    A source inside a folder engines write (the runtime root, or the sandbox sessions' prefs root
    on disk: a replay copies from an earlier session's prefs) is read through safefs: links,
    FIFOs and other non-files are skipped, never followed (QA 2026-11-13 SA-3). Returns None for
    any other source: a folder the user named may legitimately be or contain links, so the
    caller copies it as before (Phase B refinement b).
    """
    for root in _engine_roots():
        # Inside the root as written, or once its links are resolved (a link INTO a run folder
        # must not turn the strict read off).
        for base, cand in ((root, Path(os.path.abspath(src))), (root.resolve(), src.resolve())):
            if cand.is_relative_to(base) and cand != base:
                return _run_folder_pilot_files(base, str(cand.relative_to(base)), name)
    return None


def _engine_roots() -> list[Path]:
    """Return the folders engines write into: the runtime root, the sandbox prefs root, and the
    sandbox root each existing session recorded (QA CR3-3: an older session's prefs_root may sit
    under another root, e.g. after XDG_CACHE_HOME changed)."""
    roots = [paths.runtime_root(), paths.sandbox_root()]
    for s in session.list_sessions():
        if s.prefs_root and Path(s.prefs_root).parent.parent not in roots:
            roots.append(Path(s.prefs_root).parent.parent)
    return roots


def _run_folder_pilot_files(root: Path, rel: str, name: str) -> dict[str, bytes]:
    """Return {file name: contents} of the pilot's regular files in root/rel, via safefs."""
    out = {}
    for entry in safefs.names(root, rel):
        if entry.startswith(name + ".") and Path(entry).suffix in (".json", ".csg"):
            try:
                out[entry] = safefs.read(root, f"{rel}/{entry}")[0]
            except OSError:
                continue              # a link or a non-file left by that session's engine
    return out


def _copy_pilot(src: Path, name: str, prefs: Path) -> list[str]:
    """Copy one pilot's files (NAME.json, NAME.*.csg) from a players folder into the session
    (a fresh prefs folder no engine has run in yet): through safefs from an engine-written
    folder, with shutil.copy2 (contents, mode and times, QA CR2-3) from a folder the user named."""
    try:
        strict = _pilot_files(src, name)
        loose = (None if strict is not None else
                 [p for p in sorted(src.glob(f"{name}.*")) if p.suffix in (".json", ".csg")])
    except OSError as e:
        raise HarnessError(EXIT_LAUNCH, f"cannot read the pilot folder {src}: {e}",
                           "point --pilot-source at a data/players folder") from None
    if not strict and not loose:
        raise HarnessError(EXIT_LAUNCH, f"no pilot files for {name} in {src}",
                           "point --pilot-source at a data/players folder that has NAME.json")
    names = sorted(strict) if strict else [f.name for f in loose or []]
    if f"{name}.json" not in names:
        # A pilot without its .json is no pilot (the engine would start the session at the pilot
        # screen); in a run folder this is a read that failed, which must not pass as a copy that
        # merely lost its campaign files (QA XFA-6).
        raise HarnessError(EXIT_LAUNCH, f"{name}.json could not be read from {src}",
                           "point --pilot-source at a data/players folder that has NAME.json, "
                           "from a session that has stopped")
    dest = prefs / "data" / "players"
    dest.mkdir(parents=True, exist_ok=True)
    for file_name, data in (strict or {}).items():
        (dest / file_name).write_bytes(data)
    for f in loose or []:
        shutil.copy2(f, dest / f.name)
    return names


# The pilot files a session was launched with, kept in its run folder (not its prefs folder,
# which the engine rewrites: it saves a campaign's file as each mission starts). `replay` copies
# the pilot from here, so a replay starts where the original run started (QA CR-2, converged).
PILOT_AT_LAUNCH = "pilot-at-launch"


def _keep_pilot_at_launch(sess: session.Session, names: list[str]) -> None:
    """Copy the pilot files just put into the session's prefs into its run folder (see
    PILOT_AT_LAUNCH). Read back from the prefs folder through safefs: no engine has run in it yet,
    but it is a folder engines write."""
    keep = session.run_dir(sess) / PILOT_AT_LAUNCH
    keep.mkdir(exist_ok=True)
    prefs = session.prefs_dir(sess)
    for n in names:
        (keep / n).write_bytes(safefs.read(prefs, f"data/players/{n}")[0])


def _keep_live_source(e: HarnessError, note: str | None) -> None:
    """Put _live_source_note's warning into a failed launch's details (as launch_warnings, the
    key with_launch uses): a half-written copy is the likeliest cause of the failure, so the
    warning matters most there (issue #75 QA WP-3)."""
    if note:
        e.details = {**e.details,
                     "launch_warnings": [*e.details.get("launch_warnings", []), note]}


def _live_source_note(req: "LaunchRequest") -> str | None:
    """A warning when --pilot-source lies in the prefs folder of a session that still runs
    (issue #75): a running engine rewrites the pilot's campaign save as each mission starts, so a
    copy taken from it can catch a half-written file. A warning, not a refusal (the issue allows
    either; the guide already says to stop the old session first).

    Asked by launch() just before _start, so shortly before the copy (which _start makes under
    the launch lock, after the cleanup and bridge install), not after the engine is up (QA CR-2,
    WP-5). Only the prefs folder counts: the run
    folder's pilot-at-launch copy, which replay names, is never written by an engine (QA CR-1).
    A lookup that fails (an OSError, a foreign record, a timed-out scope query) gives a note
    saying so instead of failing the launch (QA CR-3/TA-2): this function only warns."""
    if not req.pilot_source:
        return None
    try:
        for other in session.list_sessions():
            if _inside(req.pilot_source, session.prefs_dir(other)) and alive(other):
                return (f"--pilot-source lies in session {other.id}, which is still running: "
                        "its engine rewrites the campaign save as each mission starts, so the "
                        f"copy may be half-written; to be sure, stop {other.id} and this session, "
                        "then launch again")
    except (HarnessError, OSError, subprocess.SubprocessError) as e:
        return f"could not tell whether --pilot-source lies in a running session ({e})"
    return None


def _campaign_save_note(req: "LaunchRequest", sess: session.Session) -> str | None:
    """A warning when a --campaign launch with a copied pilot has no save for that campaign: the
    engine then starts the campaign from its first mission, which looks like a resume that worked
    (QA XFA-6). Decided from what was COPIED (the session's PILOT_AT_LAUNCH folder), not from the
    source's listing: the strict copy skips a link or an unreadable file, and a save skipped that
    way must warn too (QA FR-6)."""
    if not (req.campaign and req.pilot_source):
        return None
    want = f"{req.pilot_name}.{req.campaign}.csg".lower()
    try:
        names = [n.lower() for n in os.listdir(session.run_dir(sess) / PILOT_AT_LAUNCH)]
    except OSError:
        names = []
    if want in names:
        return None
    return (f"no saved {req.campaign} campaign for {req.pilot_name} was copied from "
            "--pilot-source (missing, a link, or unreadable): the campaign starts from its first "
            "mission")


def _inside(path: str, root: Path) -> bool:
    """True if `path` (resolved, symlinks followed) lies inside `root`."""
    return Path(path).resolve().is_relative_to(root.resolve())


def _check_binary(binary: str) -> None:
    """Refuse (EXIT_USAGE) an engine/qtFRED path that is not an executable file."""
    b = Path(binary)
    if not b.is_file() or not os.access(b, os.X_OK):
        raise HarnessError(EXIT_USAGE, f"engine binary {binary} is not an executable file",
                           "check --binary, $FSO_BIN or $QTFRED_BIN")


def _check_extra_args(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE) extra engine arguments that would escape the session (contract C10).

    -mod/-start_mission/-pilot are the harness's own (a second -mod could push the bridge out of
    first place) and -portable_mode moves the engine's config into the working folder. The
    -output_* and -profile_write_file flags write files into the working folder, which is FS2PATH
    unless the run uses a harness shadow folder (api_docs and frame_stats do), so they are
    allowed only there (QA SA-5). Matching ignores case because FSO's own does (stricmp,
    cmdline.cpp:822), so -MOD is -mod to the engine (QA SA2-2 / CR2-3).
    """
    in_shadow = req.cwd is not None and _inside(req.cwd, paths.runtime_root() / "shadows")
    for arg in req.extra_args:
        flag = arg.lower()
        if flag == "-seed":
            # The seed is recorded in the session so replay and compare reuse it; one passed
            # here would run while the record named another (or none).
            raise HarnessError(EXIT_USAGE, "pass the seed with --seed, not as an extra argument",
                               "--seed N (1..2147483647), or --seed 0 for no seed")
        if flag.startswith(_HARNESS_ONLY_ARGS):
            raise HarnessError(EXIT_USAGE, f"extra engine argument {arg} is not allowed",
                               "the harness sets -mod, -start_mission and -pilot itself (use "
                               "--mods, --mission, --pilot); -portable_mode would move the "
                               "engine's config into the game folder; multiplayer flags are set "
                               "by --match/--role (fsoctl match create)")
        if flag.startswith(_OUTPUT_ARGS) and not in_shadow:
            raise HarnessError(EXIT_USAGE, f"extra engine argument {arg} is not allowed here",
                               "it writes files into the working folder, which is the game folder"
                               + ("" if req.network == "sandbox" else
                                  "; use api_docs or frame_stats, which run in a shadow folder"))


def _check_folders(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE) a working folder outside the runtime root, which receives the engine's
    output files, and mods the engine would load nothing of. Sets
    req.mods to their real names (paths.find_mods), which every later step relies on."""
    if req.cwd is not None and not _inside(req.cwd, paths.runtime_root()):
        raise HarnessError(EXIT_USAGE, f"working folder {req.cwd} is outside the harness's "
                           "runtime folder", "leave cwd unset; verbs that need a working "
                           "folder make a shadow folder under the runtime root")
    req.mods = paths.find_mods(req.mods)


def _check_role(req: LaunchRequest) -> None:
    """Refuse a multiplayer request that is incomplete or points at a dead match."""
    if req.role is None and req.match is None:
        # QA TA-7: multiplayer values without a role used to be dropped silently.
        if req.port is not None or req.connect is not None or req.game_name or req.closed \
                or req.wait_for_players is not None:
            raise HarnessError(EXIT_USAGE, "--port/--connect/--game-name/--closed/"
                               "--wait-for-players need --match "
                               "and --role", "fsoctl match create, then launch --match <id> "
                               "--role standalone|host|client")
        return
    if req.role is None or req.match is None:
        raise HarnessError(EXIT_USAGE, "--match and --role go together",
                           "fsoctl match create, then launch --match <id> "
                           "--role standalone|host|client")
    if req.role not in ROLES:
        raise HarnessError(EXIT_USAGE, f"unknown role {req.role!r}",
                           f"use one of {', '.join(ROLES)}")
    if req.kind != "game":
        raise HarnessError(EXIT_USAGE, "qtFRED has no multiplayer role", "drop --match/--role")
    # hasattr: Windows has no user ids of this kind (and no root to refuse).
    if hasattr(os, "getuid") and os.getuid() == 0:   # spec 5.4 (QA TA-10): as match create
        raise HarnessError(EXIT_REFUSED, "multiplayer sessions refuse to run as root",
                           "run as your normal user")
    if req.role == "standalone" and (req.mission or req.pilot_source):
        # A standalone never picks a mission: its host does (a `host` session through -almission,
        # a client carrying the mission on host setup; issue #89). It has no pilot at all.
        raise HarnessError(EXIT_USAGE, "a standalone server takes no mission and no pilot",
                           "give --mission to the host or to the first client")
    if req.role == "standalone" and req.renderer != "opengl":
        # It draws nothing (QA XFA-5): the Vulkan check after launch would stop it for no reason.
        raise HarnessError(EXIT_USAGE, "a standalone server has no renderer", "drop --vulkan")
    if req.role != "standalone" and req.pilot_mode != "create":
        # The bridge creates a MULTIPLAYER pilot only in create mode; the chooser sits on the
        # pilot screen and an existing single-player pilot is refused at the multiplayer door
        # (QA CR-8). An existing multiplayer pilot is a later feature.
        raise HarnessError(EXIT_USAGE, f"role {req.role} needs a created multiplayer pilot",
                           "pass --pilot create:<name>")
    if req.runtime_sec > match.HOLDER_RUNTIME_SEC and resolve_network(req) == "private":
        # The holder lives HOLDER_RUNTIME_SEC at most; a longer session would outlive its
        # network by design (QA SL-9 / CR-12).
        raise HarnessError(EXIT_USAGE, f"--runtime {req.runtime_sec} is longer than a match's "
                           f"network lives ({match.HOLDER_RUNTIME_SEC} s)",
                           "pass a shorter --runtime, or create a new match later")
    _check_multi_values(req)
    _check_match_room(req)


def _check_match_room(req: LaunchRequest) -> None:
    """Refuse a join into a match that is not alive, already has a server, or already has the
    session that carries the mission."""
    m = match.observe(match.load(str(req.match)))    # EXIT_NOT_FOUND
    if not match.alive(m):
        raise HarnessError(EXIT_REFUSED, f"match {req.match} is dead",
                           "create a new one with `fsoctl match create`")
    live = [s for s in sessions_in_match(str(req.match)) if not scope.is_gone(s.scope)]
    if req.role in ("standalone", "host") and any(s.role in ("standalone", "host") for s in live):
        # One server per match (QA XFK-2): a client's default connect is "the match's server",
        # which two would make ambiguous, and in a private match both panels would take 8080.
        raise HarnessError(EXIT_USAGE, f"match {req.match} already has a server",
                           "create another match for a second server")
    if req.mission and any(s.mission for s in live):
        # One mission per match (QA XFK-5): the mission is picked by whichever session becomes
        # host, so two carriers would make which mission starts order-dependent.
        raise HarnessError(EXIT_USAGE, f"match {req.match} already has a session carrying a "
                           "mission", "give --mission to one session per match")
    if req.role == "client" and req.mission and any(s.role == "host" for s in live):
        # In a player-hosted match the host's player is the game's server and picks the
        # mission; a client never reaches host setup, so its mission would be dropped unsaid.
        raise HarnessError(EXIT_USAGE, f"match {req.match} is hosted by a player, who picks the "
                           "mission", "give --mission to the host")
    if req.role == "client" and req.mission and any(s.role == "client" for s in live):
        # The standalone makes the FIRST player in the game's host, and only the host reaches
        # host setup to pick the mission (multimsgs.cpp); a carrier launched after another
        # client lands on client setup (QA CR-3, SL-2, XA-6, XN-3).
        raise HarnessError(EXIT_USAGE, f"match {req.match} already has a client, which becomes "
                           "the game's host and picks the mission",
                           "launch the session that carries --mission first (stop the other "
                           "clients if one is left over)")
    if req.role == "host" and any(s.role == "client" and s.mission for s in live):
        # The same rule from the other side: a client of a private match may be launched before
        # its server (QA TA-7, XN-3), and a player-hosted game is the host's to pick.
        raise HarnessError(EXIT_USAGE, f"match {req.match} has a client carrying a mission, which "
                           "only a standalone's game lets it pick",
                           "give --mission to the host, or run the match with a standalone")


# What may appear in the values that reach the engine's command line or multi.cfg. WHY so strict:
# the engine joins argv back into one string and re-splits it on spaces and dashes (cmdline.cpp),
# so a game name "x -pilot y" would add a flag, and multi.cfg is line-based, so a newline in the
# name would add a `+pxo` line (spec section 5.3). A mission name is a file stem: no separators,
# and no leading "-" or ".": a value starting with "-" is not taken as the flag's value, it is
# parsed as a flag of its own (cmdline.cpp:745-749; QA SA-1: `--mission -portable_mode`).
_GAME_NAME_RE = re.compile(r"^[A-Za-z0-9_.'!]+$")
# The most players a game takes, by who carries the mission: MULTI_MAX_PLAYERS (multi.h) for a
# player host, one fewer on a standalone, which takes a slot (multi_eval_join_request).
_MAX_PLAYERS = {"host": 12, "client": 11}
_CONNECT_RE = re.compile(r"^(\d{1,3}(\.\d{1,3}){3}|\[[0-9A-Fa-f:]+\]):\d{1,5}$")
_MISSION_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
# Engine buffers (FSO globalincs/pstypes.h MAX_FILENAME_LEN = 32): a longer name overflows a
# strcpy_s, whose handler is Error(), and the engine ends (QA CR-3 / TA-4 / SL-4 / XFA-8 / XFN-5).
# -start_mission is copied into Game_current_mission_filename[32] (freespace.cpp), so 31
# characters with its extension; loadCampaign copies the campaign name into current_campaign[33]
# and the engine then adds ".fc2" to it, so 27 keeps "name.fc2" inside 31; a pilot's callsign is
# CALLSIGN_LEN (27, globals.h: 32 less ".json" and its NUL).
_MAX_MISSION_NAME = 31
_MAX_CAMPAIGN_NAME = 27
_MAX_PILOT_NAME = 27
_SANDBOX_PILOT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
# The engine takes a port <= 1023 as its default (psnet2.cpp:441-443, psnet_init), and a port
# is a 16-bit value, so a recorded port and the bound one would disagree (QA SA-4).
PORT_MIN, PORT_MAX = 1024, 65535


NETWORKS = ("real", "private", "sandbox")   # "sandbox": private + bwrap, see fsoctl/sandbox.py
# The ENGINE (not the runner, not Xvfb) starts inside a fresh user+network namespace with only
# loopback: the engine binds its UDP game port on every interface at startup, single-player
# included (freespace.cpp game_init -> psnet_init; measured 2026-10-13), so without this every
# harness session is as visible on the LAN as the game itself for its whole run. No holder is
# needed for one session: the namespace lives as long as the engine process. WHY only the engine:
# X display numbers are allocated by Xvfb itself through the ABSTRACT socket, which is per network
# namespace; an Xvfb inside the namespace took the desktop's number as seen from the host and
# replaced the host's socket file (QA 2026-10-13), and a host-side allocator could not hold the
# number for the session's life (SL-1/SA-1/XFA-1). Xvfb on the host owns both its sockets, the
# engine reaches it through the filesystem socket (probed 2026-10-13: xdpyinfo in a fresh
# user+net namespace reaches a host Xvfb), and the host's X tools reach it as they always did.
# Same facts as a match: uid 0 inside maps to the real user; pathname unix sockets cross the
# boundary; nothing the engine needs is on the real network. `--network private` is the opt-in;
# the real network is the default (plan A Task 1).
# The prefix execs the program via "$@" so no argument is re-parsed by the shell and the
# engine's pid is the pid Popen returns (unshare and sh both exec; probed 2026-10-13).
PRIVATE_NET_PREFIX = ["unshare", "--user", "--map-root-user", "--net", "sh", "-c",
                      'ip link set lo up && exec "$@"', "sh"]


def resolve_network(req: LaunchRequest) -> str:
    """Return the network a session will use: a match session's is its match's (EXIT_NOT_FOUND
    for an unknown match), otherwise what was asked for, and "real" when nothing was.

    WHY "real" by default: the owner's ruling (2026-10-16), "Real network. I never meant to change
    this about how the engine works." The stock engine opens its UDP game port on every
    interface at startup; the private network is kept as an opt-in (`--network private`).
    """
    if req.match:
        return match.load(req.match).network
    return req.network or "real"


def _check_network(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE) an unknown network choice, or an explicit network on a match session
    that differs from its match's (a match session always lives in its match's network)."""
    if req.network is not None and req.network not in NETWORKS:
        raise HarnessError(EXIT_USAGE, f"unknown --network {req.network!r}",
                           f"use one of {', '.join(NETWORKS)}")
    if req.match and req.network not in (None, resolve_network(req)):
        raise HarnessError(EXIT_USAGE, "a match session always runs in its match's network",
                           "drop --network; choose the network at `fsoctl match create`")
    if resolve_network(req) == "private" and not req.match:
        for tool in ("unshare", "ip"):     # checked here so a missing tool never starts a scope
            if not shutil.which(tool):
                raise HarnessError(EXIT_LAUNCH,
                                   f"cannot make a private network: `{tool}` not found",
                                   "install util-linux and iproute2, or launch with --network real")
        if os.geteuid() == 0:              # same rule as match.create (QA SA-5)
            raise HarnessError(EXIT_REFUSED, "refusing to start a private-network session as root",
                               "run the harness as an ordinary user")
    if resolve_network(req) == "sandbox":
        _check_sandbox(req)


def _check_sandbox(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE / EXIT_REFUSED / EXIT_LAUNCH) what a sandbox session cannot do.

    Only an ordinary OpenGL game session runs sandboxed. Match sessions take their match's
    network (refused by _check_network before this). Vulkan needs the GPU, which the sandbox does
    not bind (Dustin's ruling P3, 2026-11-13). qtFRED is refused because the sandbox was built and
    tested for game cells only (what the nightly review plays). --sound is refused HERE ONLY
    (Dustin's trim, 2026-11-13: never for ordinary sessions): sound.check_device_names runs `ldd`
    on the build and loads the build's own libopenal in a host Python process, outside any
    sandbox.
    """
    # The hints never suggest another network (QA CR-2): a sandbox session runs a build nobody
    # has vouched for, and the way out of a refusal must not be to run it unsandboxed.
    if req.kind != "game":
        raise HarnessError(EXIT_USAGE, "only game sessions can run in the sandbox",
                           "qtFRED does not run sandboxed")
    if req.renderer != "opengl":
        raise HarnessError(EXIT_USAGE, "the sandbox has no GPU: OpenGL only", "drop --vulkan")
    if req.pilot_name and not _SANDBOX_PILOT_RE.fullmatch(req.pilot_name):
        raise HarnessError(EXIT_USAGE, f"pilot name {req.pilot_name!r} is not allowed in the "
                           "sandbox", "use letters, digits, _ and - only")
    if req.pilot_source and not any(_inside(req.pilot_source, r) for r in _engine_roots()):
        # SA-3: a sandbox session copies a pilot only from a harness run folder (a replay).
        raise HarnessError(EXIT_REFUSED, "a sandbox session takes a pilot only from a harness "
                           "run folder", "use pilot create:<name>, or replay a session")
    if req.sound:
        raise HarnessError(EXIT_REFUSED, "--sound is refused in the sandbox: it loads the build's "
                           "OpenAL library in a host process", "drop --sound")
    for tool, package in ((sandbox.BWRAP, "bubblewrap"), (sandbox.PRLIMIT, "util-linux"),
                          (sandbox.KEYCTL, "keyutils")):
        if not shutil.which(tool):
            raise HarnessError(EXIT_LAUNCH, f"cannot make a sandbox: `{tool}` not found",
                               f"install {package} (Fedora: dnf install {package})")
    if os.geteuid() == 0:
        raise HarnessError(EXIT_REFUSED, "refusing to start a sandbox session as root",
                           "run the harness as an ordinary user")
    free, floor = sandbox.free_bytes(paths.sandbox_root()), sandbox.free_min_bytes()
    if free < floor:
        # The watchdog would end the session at its first check (QA CR3-1); say why up front.
        raise HarnessError(EXIT_REFUSED, f"the sandbox disk has {free} bytes free, under the "
                           f"{floor}-byte floor", "free disk space, or point "
                           "FSO_HARNESS_SANDBOX_ROOT at a folder of its own on a disk with "
                           "room; for the MCP server, run mcp/register.sh again with it set")
    # The build's folder and FS2PATH are shown whole: neither may hold the user's home or sockets.
    sandbox.check_bound_folders(req.binary, str(paths.fs2path()))
    # Every mod must be there for the engine too, and none may be a link to a place the
    # user did not list. Refused here, with a hint, before any scope starts; the runner's own
    # mod_targets is the backstop for the second (QA FR-3).
    sandbox.check_mods_visible(str(Path(req.binary).resolve()), str(paths.fs2path()), req.mods)
    _warn_shared_sandbox_disk()


def _warn_shared_sandbox_disk() -> None:
    """Warn (never refuse) when another sandbox session is live on the disk this one will use.

    WHY (QA AT5-1): each sandbox's watchdog measures how far the disk's free space has dropped
    since its own launch, which assumes one sandbox session per disk at a time (the nightly
    review runs its cells one after another). A second live sandbox's writes count against this
    one's drop and can end it early: the safe direction, but worth saying up front."""
    try:
        dev = os.stat(paths.sandbox_root()).st_dev
    except OSError:
        return                        # the floor check above already read this folder
    for s in session.list_sessions():
        if s.network != "sandbox" or s.status not in ("starting", "running") or not s.prefs_root:
            continue
        try:
            same = os.stat(s.prefs_root).st_dev == dev
        except OSError:
            continue                  # its folder is gone: it is not writing to this disk
        if same:
            sandbox.warn_loudly(f"sandbox session {s.id} is live on the same disk; its writes "
                                "count against this session's free-space drop limit")
            return


def _check_mission_name(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE) a mission value that is not a plain file name, for EVERY game session:
    both -start_mission and -almission would otherwise carry it to the engine's re-split."""
    if req.kind == "game" and req.mission and not _MISSION_RE.fullmatch(req.mission):
        raise HarnessError(EXIT_USAGE, f"mission {req.mission!r} is not a plain file name",
                           "pass the mission's file name, e.g. SM1-01.fs2 (letters, digits, "
                           "_ . - and no leading - or .)")
    if req.kind == "game" and req.mission and len(req.mission) > _MAX_MISSION_NAME:
        raise HarnessError(EXIT_USAGE, f"mission name {req.mission!r} is longer than "
                           f"{_MAX_MISSION_NAME} characters", "the engine's mission name buffer "
                           "holds 31; an engine never loads a longer one")


def _check_campaign(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE) a --campaign the bridge could not carry out, and normalise its name.

    The bridge loads the campaign onto the session's pilot at the main hall (issue #68), so the
    session needs a pilot the harness creates or copies (the chooser would wait for a human), no
    -start_mission (which skips the main hall), a single-player game, and an engine from 2023-08
    or later when the scan can read the binary (issue #74). The name keeps the
    mission names' rules (a plain file name); ".fc2" is dropped because the engine adds it
    (cf_add_ext in mission_campaign_load) and the pilot file stores the bare name.
    """
    if req.campaign is None:
        return
    if req.kind != "game" or req.role is not None or req.mission:
        raise HarnessError(EXIT_USAGE, "--campaign is for a single-player game session, without "
                           "--mission, --role or --qtfred",
                           "a campaign starts at its own first (or saved) mission")
    if not _MISSION_RE.fullmatch(req.campaign):
        raise HarnessError(EXIT_USAGE, f"campaign {req.campaign!r} is not a plain file name",
                           "pass the campaign's file name, e.g. FreeSpace2.fc2")
    bare = req.campaign[:-4] if req.campaign.lower().endswith(".fc2") else req.campaign
    if len(bare) > _MAX_CAMPAIGN_NAME:
        raise HarnessError(EXIT_USAGE, f"campaign name {bare!r} is longer than "
                           f"{_MAX_CAMPAIGN_NAME} characters", "the engine stores a campaign's "
                           "name in a 32-byte buffer and ends when it overflows")
    if req.pilot_mode == "chooser":
        raise HarnessError(EXIT_USAGE, "--campaign needs a pilot the harness sets up",
                           "pass --pilot create:NAME, or existing:NAME with --pilot-source to "
                           "continue a campaign from an earlier session's pilot")
    req.campaign = bare
    # The engine floor (issue #74): the bridge's briefing records read AllowedInCampaign, which a
    # build before 2023-08 lacks, and that read ends the session at its first briefing. A build
    # the scan cannot read (a packed AppImage) is let through; the README says so.
    feats = features.of(req.binary)
    if feats.get("scanned") and not feats.get("names", {}).get("AllowedInCampaign"):
        raise HarnessError(EXIT_USAGE, "--campaign needs an engine from 2023-08 or later: a scan "
                           "of this binary found no AllowedInCampaign", "use a newer FSO build")


def _check_multi_values(req: LaunchRequest) -> None:
    """Refuse (EXIT_USAGE) multiplayer values that could carry extra flags or config lines."""
    if req.game_name is not None and not _GAME_NAME_RE.fullmatch(req.game_name):
        raise HarnessError(EXIT_USAGE, f"game name {req.game_name!r} may only contain letters, "
                           "digits and _ . ' !", "the name reaches the engine command line and "
                           "multi.cfg; pick a plain one")
    if req.role == "client" and req.connect is not None and not _CONNECT_RE.fullmatch(req.connect):
        raise HarnessError(EXIT_USAGE, f"--connect {req.connect!r} is not IP:PORT",
                           "use an IP address and port, e.g. 127.0.0.1:7808 or [::1]:7808 "
                           "(hostnames are not resolved)")
    if req.port is not None and not PORT_MIN <= req.port <= PORT_MAX:
        raise HarnessError(EXIT_USAGE, f"--port {req.port} is outside {PORT_MIN}..{PORT_MAX}",
                           "the engine silently remaps ports below 1024 and wraps larger ones; "
                           "leave --port unset to take the next free one")
    if req.wait_for_players is not None:
        if not req.mission:                 # so never a standalone: _check_role refuses it one
            raise HarnessError(EXIT_USAGE, "--wait-for-players needs --mission on the session that "
                               "starts the game", "give both to the host, or to the first client "
                               "of a standalone game")
        most = _MAX_PLAYERS[req.role]
        if not 2 <= req.wait_for_players <= most:
            raise HarnessError(EXIT_USAGE, f"--wait-for-players {req.wait_for_players} is outside "
                               f"2..{most}", "count this session's player, not a standalone (which "
                               "takes one of the engine's 12 places)")


def _refuse_unavailable(req: LaunchRequest) -> None:
    """Refuse (EXIT_REFUSED) the launch options only Linux has so far, by name. Editors are
    Plan C; sound, matches and the private and sandbox networks are Plan E. A no-op on Linux."""
    if req.kind == "qtfred":
        platform.needs_linux("an editor session (kind=qtfred)", "Plan C")
    if req.sound:
        platform.needs_linux("--sound", "Plan E")
    if req.match or req.role:
        platform.needs_linux("a match session", "Plan E")
    if req.network in ("private", "sandbox"):
        platform.needs_linux(f"--network {req.network}", "Plan E")
    if req.display != "auto":
        platform.needs_linux(f"--display {req.display}",
                             "the Linux display options (Windows sessions run on desktops)")


def _check_run_folder() -> None:
    """Refuse (EXIT_LAUNCH) a runtime root the engine could not keep its preferences under:
    on Windows, one whose path has a letter outside ASCII (platform.PREFS_PATH_ASCII_ONLY
    has the engine's reason). The harness's own folder names under the root are ASCII, so
    the root decides. (A mod's name need not be ASCII, and the engine keeps a folder per
    mod under its preferences; that, and a game folder with such a letter, are not
    measured: README, "Not run".)

    WHY refuse instead of launching (probe 12, VM, 2026-11-17): the engine there never
    starts its bridge and does not close when asked, so the launch waits its whole time,
    ends the engine by force and reports "engine exited before the bridge started" with an
    empty log and nothing to say why. The default root is under the user's profile, so a
    user whose name has such a letter meets this on the first launch and needs to be told
    the way out."""
    if not platform.PREFS_PATH_ASCII_ONLY:
        return
    root = str(paths.runtime_root_path().absolute())
    if not root.isascii():
        raise HarnessError(
            EXIT_LAUNCH,
            f"the session folder {root} has a letter outside ASCII, and FSO on Windows "
            "cannot keep its preferences under such a path (the engine would never come "
            "up)",
            "set FSO_HARNESS_RUNTIME to a folder whose whole path is ASCII (for example "
            "C:\\fso-harness\\run; spaces are fine) and that only your account can write, "
            "then launch again. For the MCP server, run mcp\\register.ps1 again with the "
            "variable set: the server does not see your shell's variables")


def _validate(req: LaunchRequest) -> None:
    """Refuse a launch request before anything is created (EXIT_USAGE / EXIT_REFUSED /
    EXIT_LAUNCH)."""
    # First, before any file or match is looked at: on an OS without the feature the answer
    # is the refusal, not a later error about a missing tool (plan B Review Focus 5).
    _refuse_unavailable(req)
    _check_run_folder()
    if req.visible and platform.NAME != "windows":
        raise HarnessError(EXIT_USAGE, "--visible is a Windows option",
                           "drop --visible: here every session runs on its own virtual "
                           "display, never on your desktop")
    _check_binary(req.binary)
    _check_folders(req)
    _check_extra_args(req)
    _check_mission_name(req)
    _check_campaign(req)
    # Role first (QA CR-9): it checks --match/--role pairing before anything reads the match,
    # which the network check does for a match session.
    _check_role(req)
    _check_network(req)
    if req.sound and (req.kind != "game" or req.role == "standalone"):
        raise HarnessError(EXIT_USAGE, "--sound is for game sessions with a window",
                           "drop --sound (qtFRED and a standalone server play no audio)")
    if req.renderdoc:
        from . import pixels  # noqa: PLC0415 -- it imports this module
        pixels.check_request(req.kind, req.renderer, req.role, req.network)
    if not isinstance(req.runtime_sec, int) or req.runtime_sec < 1:
        # Every session runs under a hard runtime cap; 0 was never "unlimited" (QA XFK-2).
        raise HarnessError(EXIT_USAGE, f"runtime {req.runtime_sec!r} is not a positive number of "
                           "seconds", "pass --runtime N with N >= 1 (default 1800)")
    if req.seed is not None and (isinstance(req.seed, bool) or not isinstance(req.seed, int)
                                 or not 0 <= req.seed <= SEED_MAX):
        raise HarnessError(EXIT_USAGE, f"seed {req.seed!r} is not 0..{SEED_MAX}",
                           "--seed N picks the engine's -seed; 0 passes none; leave it out for "
                           "a random one")
    if len(req.pilot_name) > _MAX_PILOT_NAME:
        raise HarnessError(EXIT_USAGE, f"pilot name {req.pilot_name!r} is longer than "
                           f"{_MAX_PILOT_NAME} characters", "the engine's callsign limit is 27")
    if any(c in req.pilot_name for c in "*?["):
        # The name selects the pilot's files by prefix; a glob character would widen that
        # selection to other files of the folder (QA SA-3, Phase B refinement b).
        raise HarnessError(EXIT_USAGE, f"pilot name {req.pilot_name!r} contains * ? or [",
                           "pass the pilot's plain name")
    if req.pilot_mode == "existing" and not req.pilot_source:
        raise HarnessError(EXIT_USAGE, f"pilot existing:{req.pilot_name} needs a pilot source",
                           "pass --pilot-source <data/players folder>: each session starts with "
                           "an empty prefs folder, so there is no pilot to select otherwise")
    # qtFRED saves over the file it opened, so it may only open a harness copy (QA SA-4, C9).
    if (req.kind == "qtfred" and req.mission and
            not (Path(req.mission).is_absolute()
                 and _inside(req.mission, paths.runtime_root() / "fred-missions"))):
        raise HarnessError(EXIT_REFUSED,
                           f"qtFRED may only open a staged copy of a mission, not {req.mission}",
                           "use `fsoctl fred_open <mission>`: it copies the mission into the "
                           "harness's folder and opens the copy")


def _mark_failed(sid: str, err: Exception) -> None:
    """Record a launch that failed after its session was created (so cleanup can remove it)."""
    def apply(s: session.Session) -> None:
        s.status, s.exit_info = "failed", {"error": str(err), "at": time.time()}
    session.update(sid, apply)


def _web_fields(req: LaunchRequest) -> dict:
    """Return the web panel fields for a new session: a port and a fresh login for a standalone
    (a real one's port unique on the host, a private one's DEFAULT_WEB_PORT), nothing otherwise."""
    if req.role != "standalone":
        return {}
    user, password = web_login()
    port = web_port() if resolve_network(req) == "real" else DEFAULT_WEB_PORT
    return {"web_port": port, "web_user": user, "web_password": password}


def _display_for(req: LaunchRequest) -> tuple[str | None, str | None]:
    """Return (display server, note) for the session: fsoctl.display's choice on Linux; (None,
    None) for a standalone server (no window) and on Windows (sessions run on desktops there).
    Refuses an explicit --display for a standalone, which has no display to choose (QA CR-8)."""
    if platform.NAME != "linux":
        return None, None
    if req.role == "standalone":
        if req.display != "auto":
            raise HarnessError(EXIT_USAGE, "a standalone server has no display",
                               "drop --display")
        return None, None
    return display.choose(req.display, resolve_network(req), req.renderer,
                          _live_gpu_sessions())


def _live_gpu_sessions() -> int:
    """Count live sessions (starting or running) that draw on the GPU (Weston, or Vulkan):
    display.choose charges each a reserve for what it may still load (QA SL-2, XFA-2/XFK-2:
    "running" is set the moment the engine process starts, before any texture is loaded)."""
    return sum(1 for s in session.list_sessions()
               if s.status in ("starting", "running")
               and (s.display_server == display.WESTON or s.renderer == "vulkan"))


def resolve_seed(req: LaunchRequest) -> int | None:
    """Return the -seed this launch passes, or None for none.

    None in the request picks a random seed, so every run is reproducible from its record by
    default (replay and compare read it back) while two launches still differ. 0 means no seed.
    Multiplayer and qtFRED get none: the engine seeds a netgame from the netgame (freespace.cpp
    game_level_init) and qtFRED runs no mission.
    """
    if req.kind != "game" or req.role is not None or req.seed == 0:
        return None
    if req.seed is None:
        return secrets.randbelow(SEED_MAX) + 1
    return req.seed


def _hooks_for(feats: dict, scanned: bool,
               role: str | None) -> tuple[list[str] | None, str | None, list[str], str | None]:
    """Return (the optional hooks to hand the bridge, where the list is from, the names of a
    disbelieved reference, why a cached reference gave no list: docs.reference_seen), for a
    scan result `feats` and a session with multiplayer role `role` (features.hooks_for: only
    the hooks that session uses are listed, or missed).

    A file the scan could not read as an engine gets no list (None, None), as before: its hooks
    stay off. Otherwise the list is the scan's ("scan"), and, when api_docs has made a
    reference for this build, the engine's own list of its hooks ("reference"): a scan misses a
    name that an optimized build does not store as one string (probe-results section 31).

    WHY only for a scanned file: any file has a hash, and a script's hash says nothing of the
    engine it starts. A reference filed under a wrapper's hash describes whichever engine the
    wrapper ran when api_docs was called, and a hook of another engine ends the session
    (release.engine_of's QA FR-1 is the same hazard).
    WHY a reference that lacks a name the scan found is not believed: in the engine source
    each of these names is a string literal in one place, its hook's registration (read
    2026-12-21), so the scan's find is evidence the build has the hook. A reference without it
    is not this binary's, or its format changed: the scan's list stands and the launch says so
    (_hook_note).
    """
    if not scanned:
        return None, None, [], None
    wanted = features.hooks_for(role)
    hooks, sha = [h for h in feats["hooks"] if h in wanted], feats.get("sha12")
    if not isinstance(sha, str):
        return hooks, "scan", [], None
    from . import docs  # noqa: PLC0415 - docs imports this module
    offered, unread = docs.reference_for(sha)
    if offered is None:
        return hooks, "scan", [], unread
    # over everything the scan found, not this role's share: it judges the reference
    mismatch = [h for h in feats["hooks"] if h not in offered]
    if mismatch:
        return hooks, "scan", mismatch, None
    return [h for h in wanted if h in offered], "reference", [], None


# What a launch says can settle a scan's miss, by why no reference gave the list
# (docs.reference_seen; "sandbox" for a sandboxed session, whatever the cache holds).
_HOOK_REMEDY = {
    None: "run `api_docs` for this build once and later launches use the engine's own list",
    "sandbox": "its API reference would settle it, but api_docs runs a build outside the sandbox",
    "unusable": ("an API reference of this build is cached but could not be used for the list "
                 "(damaged, or a format this harness does not read): `api_docs --refresh` "
                 "remakes it, and if this warning stays after that, the format is the cause"),
    "cut": ("the API reference cache ({root}) holds more entries than a launch looks at, so a "
            "reference of this build may be there unread: clear old folders out of it")}


def _hook_remedy(sess: session.Session) -> str:
    """Return the remedy line for this session's scan miss (_HOOK_REMEDY); a word in the record
    that is none of its keys (a damaged record) gets the plain one."""
    key = "sandbox" if sess.network == "sandbox" else sess.switches.get("hooks_unread")
    text = _HOOK_REMEDY.get(key if isinstance(key, str) else None, _HOOK_REMEDY[None])
    if "{root}" not in text:
        return text
    from . import docs  # noqa: PLC0415 - docs imports this module
    try:
        root = str(docs._cache_root())       # the folder a launch looks at, wherever it is
    except RuntimeError:                     # no home folder to look under
        root = "fso-harness/docs in the user's cache folder"
    return text.format(root=root)


def _hook_note(sess: session.Session) -> str | None:
    """Return a launch warning when this session's hook list is a scan's and lacks some of the
    hooks the bridge can use, else None. A scan's miss is not proof: the build may store the
    name in pieces, and then no record of that kind is written; only bridge_info says why, to
    an agent that thinks to ask it.

    Alarm cost: one line in the launch reply, at every launch of such a build until a reference
    for it exists (then the list is the engine's own and there is nothing to warn of). The
    remedy named is api_docs, except for a sandboxed session: api_docs runs the build outside
    the sandbox (issue #49), so there the note only says what would settle it. Where a
    reference IS cached and could not be used, the note says that and names --refresh, since
    plain api_docs would answer from its cache and change nothing (QA HF-4).
    """
    sw = sess.switches
    if sess.kind != "game" or sw.get("hooks_from") != "scan":
        return None
    listed = sw.get("hooks") or []
    off = [h for h in features.hooks_for(sess.role) if h not in listed]
    mismatch = sw.get("hooks_mismatch") or []
    if not off and not mismatch:
        return None
    sandboxed = sess.network == "sandbox"
    missing = ("a scan of the engine file found no " + ", ".join(off) + ": the build lacks "
               "them or stores the name in pieces, and no record that needs them is written")
    if mismatch:
        return ("the cached API reference of this build does not list " + ", ".join(mismatch)
                + ", which a scan of the engine file found, so it was not believed and the "
                "hook list is the scan's" + ("" if sandboxed else
                                             "; `api_docs --refresh` remakes the reference")
                + ("; " + missing if off else ""))
    return missing + "; " + _hook_remedy(sess)


def _repeat_switches(req: LaunchRequest) -> dict:
    """The switches that carry the seed and the build's optional hooks to the bridge.

    "hooks" lists the optional hooks the bridge may subscribe to, and it subscribes to no
    other: engine.addHook with a name the build lacks ends a -noninteractive session. The list
    is the scan's (features.of), completed from the build's own reference when api_docs has
    made one (docs.reference_hooks); "hooks_from" says which, and is None when there is no list.
    """
    if req.kind != "game":
        return {"seed": None, "hooks": [], "poll_events": False, "observe": 0}
    feats = features.of(req.binary)
    # -seed goes only to a build whose scan found it: an engine shows a dialog for a flag it does
    # not know (cmdline.cpp os_validate_parms; WP-11). A build that could not be scanned gets it
    # only when the caller asked for one, since it may be an engine without -seed (QA FR7-6); its
    # hook list is left out (_hooks_for), so the bridge says "not listed by the harness".
    scanned = feats.get("scanned", True)
    if feats["flags"].get("-seed") or (not scanned and req.seed is not None):
        seed = resolve_seed(req)
    else:
        seed = None
    hooks, source, mismatch, unread = _hooks_for(feats, scanned, req.role)
    return {"seed": seed, "hooks": hooks, "hooks_from": source,
            # names the scan found that a cached reference does not list (the reference was
            # not believed), and why a cached reference gave no list at all; empty and None in
            # every ordinary launch, and both kept off the bridge's file
            "hooks_mismatch": mismatch, "hooks_unread": unread,
            # The engine file as it was at launch (issue #51): answers about this session worked
            # out later from the file (the lua check's API reference, the repeatability note)
            # compare against it, because a rebuild or a newer nightly can replace the file under
            # the running engine. "features" is the launch's own scan, used instead of a new one.
            # "engine_hash" names the API reference of the engine as launched (docs.cache_dir);
            # the stamp and the hash come from the scan's one open file when it read one (QA FR-2)
            "engine_file": feats.get("stamp") or engine_file_stamp(req.binary), "features": feats,
            "engine_hash": feats.get("sha12"),
            # The bridge compares mission event states once per mission second for the event
            # log (up to two sexp evaluations an event: all on a run's first pass, then 100 a pass).
            # Not a standalone: the comparing pass runs on gameplay frames, which it never has,
            # and `checks` reads a True here as "compared" (issue #89 QA CR-4; the bridge's
            # mission record says False there too).
            "poll_events": req.role != "standalone",
            # The bridge this launch installs has the observation commands (wait, advance,
            # events, sitrep, trace...). Python reads it from the session record to choose the
            # bridge-side wait over polling; a session from an older fsoctl has no such key.
            "observe": OBSERVE_LEVEL}


_stamp = features.stamp_of


def check_takes_seed(binary: str) -> None:
    """Raise EXIT_REFUSED unless the build at `binary` is known to take -seed (its scan found
    the flag). For --require-seed on replay and compare (issue #88): a build without -seed runs
    unseeded whatever is asked; one that could not be scanned (a packed AppImage) is passed
    -seed when one is asked, but whether it takes it is unknown (W88-5). A comparison or
    replay of either may differ for that reason alone. Checked before any engine starts.
    """
    _check_binary(binary)   # the scan reads a missing file as "not scanned" (C88-4, W88-6)
    feats = features.of(binary)
    if not feats.get("scanned", True):
        raise HarnessError(EXIT_REFUSED, f"{binary}: could not be scanned (a script or a packed "
                           "AppImage), so it is not known to take -seed (--require-seed)",
                           "point at the engine itself, or drop --require-seed")
    if not feats["flags"].get("-seed"):
        raise HarnessError(EXIT_REFUSED, f"{binary}: this build has no -seed, so it would run "
                           "unseeded (--require-seed)", "use a build that has -seed, or drop "
                           "--require-seed")


def runs_launched_file(sess: session.Session) -> bool | None:
    """Whether the running engine's own image is the file the launch scanned: False when it is
    not (a rebuild landed between the scan and the engine's start, QA FR-2), None when that
    cannot be asked. Linux only: /proc/<pid>/exe names the running image even after the file at
    its path was replaced. Asked only when the process runs the launched path at all: a packed
    AppImage or a wrapper script runs some other file by design (QA FR2-1). Then compares the whole
    stamp: an inode number can be reused (FR2-5), and an in-place rewrite before the engine starts
    keeps the inode (XFA-4). A `touch` on the running file reads as not launched too, which only
    skips the lua check, the safe side."""
    then = sess.switches.get("engine_file")
    if not sess.engine_pid or not then or len(then) != 4 or not platform.PROC_EXE:
        return None
    exe = f"/proc/{sess.engine_pid}/exe"
    try:
        runs = os.readlink(exe).removesuffix(" (deleted)")
        if runs != os.path.realpath(sess.engine):
            return None
        st = os.stat(exe)
    except OSError:
        return None
    return _stamp(st) == list(then)


# Kept in the session record for fsoctl only: the bridge never reads them, and bridge_info would
# echo a nanosecond time it cannot hold exactly (QA CR-9/TA-10).
_HOST_ONLY_SWITCHES = ("engine_file", "features", "engine_hash", "engine", "lib_dir",
                       "hooks_mismatch", "hooks_unread", "renderdoc")


def _bridge_switches(switches: dict) -> dict:
    """The switches the bridge is given (switches.txt): all but _HOST_ONLY_SWITCHES."""
    return {k: v for k, v in switches.items() if k not in _HOST_ONLY_SWITCHES}


def engine_file_stamp(binary: str) -> list[int] | None:
    """The stamp (_stamp) of the engine file `binary` starts (the one an AppRun names), or None
    when it cannot be read."""
    try:
        st = Path(release.engine_of(binary)[0] or binary).stat()
    except OSError:
        return None
    return _stamp(st)


def engine_file_changed(sess: session.Session) -> bool | None:
    """True if the session's engine file is no longer the one it launched (a rebuild in place, a
    newer release unpacked over it, the file deleted: QA CR-4), False if it is, None when the
    record has no stamp (older than issue #51) or the file cannot be read."""
    then = sess.switches.get("engine_file")
    if not then:
        return None
    try:
        st = Path(sess.engine).stat()
    except FileNotFoundError:
        return True
    except OSError:
        return None
    now = _stamp(st)
    # a two-number stamp is [size, mtime_ns], from before the device and inode were added
    return (now[2:] if len(then) == 2 else now) != list(then)


def _prepare(req: LaunchRequest, memory_max: str | None = None,
             held: contextlib.ExitStack | None = None) -> tuple[session.Session, bool]:
    """Validate, install the bridge, create the session, hand it its switches, copy a pilot.

    Receives: memory_max (the scope's MemoryMax value, stored in the session), held (see
    bridge_install.install). Returns (session, bridge_refreshed). The switches file is
    switches.txt, not .json: OpenGL startup deletes *.json and *.bin from mod cache folders before
    the bridge can read them (probe results section 14).
    """
    _validate(req)
    # Before anything is installed or created: an explicit --display weston that cannot run is
    # refused here, like every other launch option.
    server, note = _display_for(req)
    fs2 = paths.fs2path()
    # Before new_session: bridge_install refuses a refresh while any harness scope runs, and this
    # session has no scope yet, so it never counts itself.
    refreshed = bridge_install.install(fs2, held)["updated"] if req.kind == "game" else False
    engine, lib_dir = release.engine_of(req.binary)
    sess = session.new_session(kind=req.kind, binary=str(Path(req.binary).resolve()),
                               fs2path=str(fs2), mods=req.mods, mission=req.mission,
                               renderer=req.renderer, width=req.width, height=req.height,
                               display_server=server, display_note=note,
                               switches={**{k: getattr(req, k) for k in _SWITCH_NAMES},
                                         **_repeat_switches(req),
                                         "engine": engine, "lib_dir": lib_dir,
                                         **({"renderdoc": True} if req.renderdoc else {})},
                               allow_eval=req.allow_eval, extra_args=req.extra_args,
                               cwd=req.cwd, runtime_sec=req.runtime_sec, memory_max=memory_max,
                               match=req.match, role=req.role,
                               port=(assign_port(req.match, req.port) if req.match
                                     else host_port(None) if resolve_network(req) == "real"
                                     and req.kind == "game" else None),
                               # Only a client joins anything: asking for "the match's server"
                               # while launching the server itself would refuse in a real match.
                               connect=(req.connect or (default_connect(str(req.match))
                                                        if req.role == "client"
                                                        else f"127.0.0.1:{DEFAULT_GAME_PORT}")),
                               game_name=req.game_name, closed=req.closed,
                               network=resolve_network(req), sound=req.sound,
                               visible=req.visible, **_web_fields(req))
    if platform.NAME == "windows" and not req.visible:
        # Out of sight: the session's own desktop, named like its scope (win_desktop). The
        # record is already on disk where other commands list it, so this goes through the
        # locked update like every later change.
        def on_its_own_desktop(rec: session.Session) -> None:
            rec.desktop = rec.scope
        sess = session.update(sess.id, on_its_own_desktop)
    try:
        if req.kind == "game":
            chan = paths.channel_dir(session.prefs_dir(sess))
            chan.mkdir(parents=True)
            (chan / "switches.txt").write_text(json.dumps(_bridge_switches(sess.switches)),
                                               encoding="utf-8")
            if req.allow_eval:
                (chan / "allow_eval").touch()
            if platform.NAME == "windows":
                _write_engine_settings(sess)
        if req.role is not None:
            # Read by the engine through cfile (CF_TYPE_DATA), so the session's private prefs
            # data/ wins over anything in the game folder (spec section 3). Every match role gets
            # one (QA SA-8): a +pxo left in the user's game folder must never reach a host.
            cfg = session.prefs_dir(sess) / "data" / "multi.cfg"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            web_root = None
            if sess.web_port is not None:
                # Empty and private to this session (QA SA-1); see multi_cfg_text.
                # Absolute: mongoose resolves a relative root against the engine's working
                # folder, not ours (a relative FSO_HARNESS_RUNTIME; Phase B SL NIT).
                web_root = (session.run_dir(sess) / "webui").resolve()
                web_root.mkdir(mode=0o700)
            cfg.write_text(multi_cfg_text(str(req.game_name or req.match), sess.web_port,
                                          sess.web_user, sess.web_password,
                                          str(web_root) if web_root else None), encoding="utf-8")
        if req.pilot_source:
            _keep_pilot_at_launch(sess, _copy_pilot(Path(req.pilot_source), req.pilot_name,
                                                    session.prefs_dir(sess)))
        if req.sound:
            module = sound.create_sink(sess.id)

            def keep_module(s: session.Session) -> None:
                s.sound_module = module
            sess = session.update(sess.id, keep_module)      # first: the except below needs it
            sound.write_device_prefs(session.prefs_dir(sess), sess.id)
            # A script that has to be run itself goes in as it is, and is refused: what its engine
            # will load cannot be told from here.
            sound.check_device_names(sess.engine if sess.lib_dir else sess.binary, sess.id,
                                     sess.lib_dir, sess.cwd or sess.fs2path)
    except BaseException as e:      # incl. SystemExit/KeyboardInterrupt (fix-wave-2 R3)
        # No scope exists yet, so nothing calls stop for this session: unload its sink here.
        sink_error = (sound.remove_sink(sess.sound_module, sess.id)
                      if sess.sound_module is not None else None)
        _mark_failed(sess.id, e)
        if isinstance(e, HarnessError) and sink_error:
            e.details["sound_sink_error"] = sink_error + " (`fsoctl cleanup` retries)"
        if isinstance(e, HarnessError):
            e.details.setdefault("id", sess.id)
        raise
    return sess, refreshed


def _write_engine_settings(sess: session.Session) -> None:
    """Put the engine setting "do not pause when the window is not in front" into the
    session's prefs before the engine starts (Windows sessions).

    WHY (first Windows session, 2026-11-16: the mission paused itself one second in): the
    engine pauses a single-player mission whenever its window is not the foreground window
    (freespace.cpp game_poll). A window on a hidden desktop never is, and a visible one stops
    being it as soon as the user clicks elsewhere. The command-line switch for this,
    -no_unfocused_pause, is read only when the engine's in-game options are off
    (pause_if_unfocused), and they are on by default; the value that counts is the option
    Game.UnfocusedPause, read from data/<first mod>_settings.ini under the prefs folder
    (osregistry.cpp; the first mod is always the bridge). Source read at 26.2.0.
    WHY not on Linux: there the window is the only one on its own display and stays in
    front; nothing needs changing, so nothing is.
    """
    data = session.prefs_dir(sess) / "data"
    data.mkdir(exist_ok=True)
    (data / f"{paths.BRIDGE_MOD}_settings.ini").write_text("[Game]\nUnfocusedPause=false\n",
                                                         encoding="utf-8")
    _keep_out_of_legacy_mode(sess)


def _keep_out_of_legacy_mode(sess: session.Session) -> None:
    """Create an empty fs2_open.ini in the session's prefs folder (Windows sessions), so the
    engine keeps its files there and not in the game folder.

    WHY (a contributor's Windows machine, 2026-12-08: six launches, none ready; probe-results
    section 26): on Windows the engine runs in "legacy config mode" when a
    Software\\Volition\\FreeSpace2 registry key exists (a retail or GOG install, an old
    launcher, any earlier FSO run in legacy mode) and <prefs>\\fs2_open.ini does not
    (os_is_legacy_mode, osapi.cpp). In that mode it ignores FSO_PREFERENCES_PATH and uses the
    working folder for everything (os_get_config_path, cf_build_root_list): the bridge never
    read switches.txt and wrote its heartbeat to FS2PATH\\fso_harness_bridge\\data\\cache,
    where the launch never looks. With both present, the newer one wins; this file is made
    just before the engine starts, so it is newer than the key unless another legacy-mode
    engine writes to the key in between. Empty: the engine reads it as its settings, and an
    empty file is no settings (profile_read). Not on Linux: there the legacy location is
    ~/.fs2_open, and the session's own HOME (envsetup) has none."""
    (session.prefs_dir(sess) / "fs2_open.ini").touch()


def _wait_window(sid: str, timeout: float) -> None:
    """Block (bounded) until qtFRED's editor window is up on the session display.

    Its splash screen appears first under the same process; the editor is the window titled with
    the mission file name (xwin.main_window), so readiness waits for that one.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = session.load(sid)
        if s.display and s.engine_pid and xwin.main_window(s.display, session.window_owner(s),
                                                           s.kind, s.mission):
            return
        if s.status in ("exited", "failed"):
            raise HarnessError(EXIT_ENGINE, "qtFRED exited during startup", "see `fsoctl log <id>`")
        time.sleep(0.5)
    # EXIT_TIMEOUT like the game's readiness timeout, so agents branch on one code (QA CR-15).
    raise HarnessError(EXIT_TIMEOUT, f"qtFRED's editor window did not appear in {timeout:.0f}s",
                       "see `fsoctl log <id>` and take a screenshot")


def _runner_argv(sid: str) -> list[str]:
    """The command that starts the runner of session `sid`.

    -P (Python 3.11+): leave the current folder off the module search path. WHY (QA Plan B,
    SA-1): under -m Python puts that folder first, ahead of PYTHONPATH. The runner is
    host-side code, outside the sandbox too, and the folder `fsoctl` was typed in may be the
    checkout or mod under test; a folder named fsoctl or a file named like a standard module
    lying there was what the runner loaded. -P drops only that folder; PYTHONPATH stays.
    """
    return [sys.executable, "-P", "-m", platform.RUNNER_MODULE, sid]


def _runner_env() -> dict:
    """Environment for the runner: the caller's, plus PYTHONPATH so `-m fsoctl.runner` imports
    this same package even when fsoctl is not installed (e.g. run from a checkout)."""
    env = dict(os.environ)
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (pkg_parent, env.get("PYTHONPATH")) if p)
    return env


def _abandon(sid: str, err: HarnessError) -> None:
    """Stop a session whose launch failed after it was created; put its id in err.details.

    A failure to stop is reported in err.details["stop_error"] instead of replacing `err`, so the
    caller still sees why the launch failed (and can run crash_report on the id).
    """
    err.details.setdefault("id", sid)
    try:
        stop(sid)
    except HarnessError as stop_err:
        err.details["stop_error"] = stop_err.message


def _stop_on_cancel(sid: str) -> None:
    """Stop a session whose launch is being cancelled (SystemExit from SIGTERM, Ctrl-C).

    WHY: those are not HarnessErrors, so the failure handlers never ran and the engine held a
    session slot until RuntimeMaxSec (fix-wave-2 R3). The caller re-raises the cancellation; a
    stop failure can only be reported on stderr, since the cancellation is what propagates.
    """
    try:
        stop(sid)
    except HarnessError as e:
        print(f"fsoctl: could not stop session {sid}: {e.message}", file=sys.stderr)


def _start(req: LaunchRequest,
           held: contextlib.ExitStack | None = None) -> tuple[session.Session, bool]:
    """Under launch.lock: check capacity, prepare the session, and start its runner's scope.
    held: see bridge_install.install.

    Returns (session, bridge_refreshed). WHY the lock also spans scope.start (QA SL-1): a
    "starting" session counts toward the cap only once its scope is active, so the next launch
    must not look before this one's scope exists.
    """
    # The runner ends the run itself at runtime_sec (engine first, Xvfb last); RuntimeMaxSec is
    # the backstop for a runner that cannot, RUNTIME_BACKSTOP_SEC later (QA SL-1).
    # Before the runtime root exists: a root the engine cannot use is refused with nothing
    # made in it and no cleanup run there (cross-family review XFK-3).
    _check_run_folder()
    props = scope.caps(runtime_sec=req.runtime_sec + RUNTIME_BACKSTOP_SEC)
    memory_max = next((p.split("=", 1)[1] for p in props if p.startswith("MemoryMax=")), None)
    with session.file_lock(paths.runtime_root() / "launch.lock", _LOCK_WAIT):
        _auto_cleanup(req.pilot_source)
        check_capacity()
        sess, refreshed = _prepare(req, memory_max, held)
        try:
            # The runner (and its Xvfb) stay on the host; the runner puts the ENGINE into the
            # session's network (runner.engine_argv: the match's namespace via nsenter, or its own
            # via PRIVATE_NET_PREFIX). See the PRIVATE_NET_PREFIX comment for why not the runner.
            runner_argv = _runner_argv(sess.id)
            if sess.desktop:
                props = [*props, f"Desktop={sess.desktop}"]   # read by win_scope.start only
            scope.start(sess.scope, runner_argv, _runner_env(),
                        session.run_dir(sess) / "runner.log", props)
        except HarnessError as e:
            _abandon(sess.id, e)
            raise
        except BaseException:
            _stop_on_cancel(sess.id)
            raise
    return sess, refreshed


def _quote_heartbeat(err: HarnessError, sess: session.Session) -> None:
    """Add the bridge's error count, last error and switch outcomes to a failed launch (SF-1)."""
    if sess.kind != "game":
        return
    hb = channel.Channel(sess).heartbeat()
    if not hb:
        return
    err.details["heartbeat"] = {k: hb.get(k) for k in ("state", "errors", "last_error",
                                                       "switches")}
    if hb.get("errors"):
        err.message += f" (bridge errors: {hb['errors']}, last: {hb.get('last_error')})"


def engine_holds(sess: session.Session, proto: str, port: int | None) -> bool:
    """True when the session's OWN engine holds a listening `proto` socket ("udp"/"tcp") on
    `port` in its match's network.

    The query itself is the platform's (procs.socket_owner_pids: `ss` on Linux, `netstat` on
    Windows). For a private match it runs through nsenter because the socket exists only there
    (`ss` on the real network must show nothing, spec section 5.1); for a real match the prefix
    is empty and it runs on the host. WHY the owner check (QA CR-1/TA-3/SL-1): on the host any
    program can hold the port (a stock game, another runtime root), and an engine whose bind failed
    carries on without networking, so "some socket on the port" said ready for a server nobody
    could join. `-p` names the owning pid; the engine is the recorded engine_pid (nsenter and the
    private prefix exec it, so the pid is the engine's).
    """
    if port is None or sess.engine_pid is None:
        return False
    try:
        inside = None           # an ordinary real-network session: its socket is on the host
        if sess.match:
            its_match = match.load(sess.match)

            def inside(argv: list[str]) -> subprocess.CompletedProcess:
                """Run the query in the match's network."""
                return match.run_inside(its_match, argv)
        return sess.engine_pid in procs.socket_owner_pids(proto, port, inside)
    except (HarnessError, subprocess.TimeoutExpired, OSError):
        # A holder that died between two reads, or a query that hangs, is "not listening",
        # never a crashed status read (QA SL-6).
        return False


def listening(sess: session.Session) -> bool:
    """True when the standalone's own engine holds its UDP game port (standalone readiness)."""
    return engine_holds(sess, "udp", sess.port)


_WEB_PANEL_WAIT = 10.0    # seconds launch waits for the panel after the game port is up
_GAME_PORT_WAIT = 10.0    # seconds launch waits for a real-network engine's game port


def _check_game_port(sess: session.Session, warnings: list[str]) -> None:
    """After ready, make sure a real-network engine holds its own game port.

    The test bind (port_free) cannot close the gap before the engine binds: another runtime
    root or program can take the port, and the engine then carries on with networking off. A
    standalone's readiness is already its own socket. A HOST that lost its port would be a
    server nobody can join while clients are sent to the other program, so that fails the
    launch (EXIT_LAUNCH); any other session gets a warning (plan A QA XFA-3).
    """
    if sess.network != "real" or not sess.port or sess.role == "standalone":
        return
    deadline = time.monotonic() + _GAME_PORT_WAIT
    while not engine_holds(sess, "udp", sess.port):    # bounded by the deadline
        if time.monotonic() >= deadline:
            text = (f"the engine does not hold its UDP game port {sess.port} (another program "
                    "or harness root took it); it runs with networking off")
            if sess.role == "host":
                raise HarnessError(EXIT_LAUNCH, f"host: {text}", "launch again for a new port")
            warnings.append(text)
            return
        time.sleep(0.25)


def web_panel_up(sess: session.Session, wait: float = 0.0) -> bool:
    """True when the standalone's own engine holds its web panel's TCP port, polling up to
    `wait` seconds (bounded). The engine logs a failed panel bind and carries on (mongoose.c
    set_ports_option, stand_gui-unix.cpp std_configLoaded ignores mg_start's result), so the
    login is only reported while the panel is really this engine's (QA SA-2/SL-2)."""
    deadline = time.monotonic() + wait
    while True:                 # bounded by the deadline (one pass when wait is 0)
        if engine_holds(sess, "tcp", sess.web_port):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def _wait_listening(req: LaunchRequest, sid: str) -> None:
    """Block (bounded) until the standalone listens; EXIT_TIMEOUT / EXIT_ENGINE otherwise.

    A standalone runs no bridge frames (no window, no Lua UI; its hooks still log, probe-results
    section 32), so the heartbeat cannot be its readiness; the socket it binds is.
    """
    deadline = time.monotonic() + req.ready_timeout
    port = None
    while time.monotonic() < deadline:      # bounded by the deadline
        s = session.load(sid)
        port = s.port
        if s.status in ("exited", "failed"):
            raise HarnessError(EXIT_ENGINE, "the standalone server exited during startup",
                               "see `fsoctl log <id>`")
        if s.status == "running" and listening(s):
            return
        time.sleep(0.5)
    raise HarnessError(EXIT_TIMEOUT, f"the standalone never listened on port {port} in "
                       f"{req.ready_timeout:.0f}s", "see `fsoctl log <id>`")


def _wait_ready(req: LaunchRequest, sid: str) -> dict:
    """Block (bounded) until the session is ready; return the first heartbeat ({} for qtFRED and
    for a standalone server, whose bridge runs no frames)."""
    if req.role == "standalone":
        _wait_listening(req, sid)
        return {}
    try:
        if req.kind == "game":
            return channel.Channel(session.load(sid)).wait_ready(
                req.ready_timeout, lambda: _alive_or_starting(sid))
        _wait_window(sid, req.ready_timeout)
        return {}
    except HarnessError as e:
        if e.code != EXIT_ENGINE:
            raise
        raise _early_exit_error(sid, e) from None


_NAMESPACE_WORDS = ("unshare:", "nsenter:", "ip:")


def _early_exit_error(sid: str, err: HarnessError) -> HarnessError:
    """Turn "the engine exited before it was ready" into an error that says why, from engine.log's
    tail. The unshare/nsenter/ip prefix runs in front of the engine, so when the private network
    cannot be made (user namespaces disabled, iproute2 missing) the only evidence is that log line;
    without this the user got "run crash_report" for an engine that never ran (QA SL-2, TA-4)."""
    sess = session.load(sid)
    tail = _engine_log_tail(sess)
    if sess.network == "sandbox":
        # QA CR-2: the advice never depends on text the build under test wrote, and never points
        # at another network. A sandbox that could not be set up is recorded by the runner
        # itself (exit_info "error"), not recognised in the log.
        reason = (sess.exit_info or {}).get("error")
        return HarnessError(EXIT_LAUNCH if reason else err.code,
                            f"the sandboxed engine ended before it was ready"
                            f"{': ' + reason if reason else ''}",
                            f"engine.log (the build's own output, and bwrap's): {tail}")
    runner_error = (sess.exit_info or {}).get("error")
    if runner_error:
        # The runner failed before the engine ran (a display that did not start, a private
        # network prefix that could not be built) and recorded why (QA XFA-8).
        return HarnessError(EXIT_LAUNCH, f"the session could not start: {runner_error}",
                            f"engine.log: {tail}")
    if any(w in tail for w in _NAMESPACE_WORDS):
        return HarnessError(EXIT_LAUNCH,
                            f"the engine could not start in its private network: {tail}",
                            "user namespaces or `ip` are unavailable on this host; "
                            "launch with --network real to use the machine's network")
    return HarnessError(err.code, err.message, f"{err.hint} (engine.log: {tail})")


def _engine_log_tail(sess: session.Session, lines: int = 5) -> str:
    """Return the last `lines` lines of engine.log joined with " | ", read through safefs and
    at most 64 KiB from its end (the engine decides its size), or a note why there are none."""
    try:
        data, _ = safefs.read_tail(session.run_dir(sess), "engine.log", 64 << 10)
    except OSError:
        return "(no engine.log)"
    text = data.decode(errors="replace").strip()
    return " | ".join(text.splitlines()[-lines:]) if text else "(engine.log is empty)"


def _warnings(req: LaunchRequest, found: dict) -> list[str]:
    """Return launch warnings: an OpenGL game whose renderer could not be confirmed (SF-16)."""
    if req.role == "standalone":
        return []                     # draws nothing; "renderer unknown" would be noise
    if req.kind == "game" and req.renderer == "opengl" and found["renderer"] == "unknown":
        return ["renderer unknown: the engine had mapped neither Mesa GL nor a Vulkan driver, so "
                "the harness cannot confirm what draws the frames"]
    return []


def _run_by_its_script(sess: session.Session) -> list[str]:
    """Return a warning when the engine is started by its script after all (release.engine_of): the
    two things that then do not work say nothing, or nothing useful, when they fail."""
    if sess.lib_dir or sess.engine == sess.binary:
        return []
    return [f"{sess.binary} is run as it is, because it is not a release's AppRun as shipped or "
            "its path holds one of = : ; (then move the release): --sound is refused, and an "
            "argument with a space may reach the engine in pieces"]


def _dropped_seed(req: LaunchRequest, switches: dict) -> str | None:
    """Return a warning when the request carries a seed and the launch did not pass it (the
    build's scan found no -seed flag, see _repeat_switches), else None. Without it the reply only
    shows seed null, which reads like a launch that asked for none."""
    # resolve_seed is the one place that says which launches take a seed at all (not qtFRED, not
    # a netgame, not --seed 0), so the exemptions cannot drift apart. It is only reached with a
    # seed in the request, where it draws nothing at random.
    if req.seed and resolve_seed(req) == req.seed and not switches.get("seed"):
        return (f"seed {req.seed} was not passed: no -seed flag was found in this build, so "
                "this run is unseeded")
    return None


def launch(req: LaunchRequest) -> dict:
    """Start a session and return it once ready (see _launch). On Windows the launch keeps the
    installed bridge open until it returns (bridge_install.install)."""
    with contextlib.ExitStack() as held:
        return _launch(req, held)


def _launch(req: LaunchRequest, held: contextlib.ExitStack) -> dict:
    """Start a session and return it once ready. held: what this launch keeps open while it runs.

    Returns {id, display, renderer, libraries, state, bridge_refreshed, errors, last_error,
    switches, warnings, sound, match, role, port, web_panel, holder_pid}; errors/last_error/
    switches come
    from the bridge heartbeat (contract C3); sound is {sink, streams} for a --sound session.
    Every failure after the session exists stops it and carries details["id"] (QA CR-5, TA-4);
    a failure also carries the live --pilot-source warning in details["launch_warnings"] (#75).
    """
    # Before the lock, the cleanup and the session count: on an OS without the feature the
    # answer is the refusal, whatever else is wrong (QA Plan B, TA-10).
    _refuse_unavailable(req)
    # The root check (only reads) before the note: listing sessions makes the root, and a root
    # the engine cannot use is refused with nothing made in it (QA XFK-3; issue #75 QA WP-1).
    _check_run_folder()
    live_source = _live_source_note(req)        # before the copy _start makes (issue #75)
    try:
        sess, refreshed = _start(req, held)
    except HarnessError as e:      # e.g. the copy itself failing on a file mid-rewrite (QA FRW-1)
        _keep_live_source(e, live_source)
        raise
    try:
        hb = _wait_ready(req, sess.id)
        sess = session.load(sess.id)
        # Issue #62: the engine's first mouse move, at once after the bridge's first frame, so it
        # lands on a startup screen and never in flight (the checks below can take seconds; QA
        # CR-2). xinput imports launcher, hence the import here and not at the top.
        from . import xinput  # noqa: PLC0415
        primed = xinput.prime_pointer(sess)
        if req.role == "standalone":
            found = {"renderer": "none", "libraries": []}      # no window, nothing mapped
        else:
            found = renderer.classify(procs.loaded_libraries(sess.engine_pid or 0))
        if req.kind == "game" and req.renderer == "vulkan" and found["renderer"] != "vulkan":
            raise HarnessError(EXIT_LAUNCH,
                               f"asked for Vulkan, engine came up as {found['renderer']}",
                               "check VK_ICD_FILENAMES and that the engine was built with Vulkan")
        # Inside the try: a stream on another sink (or none) fails the launch and stops the
        # engine. The engine has opened its audio device by now (the bridge reported a state).
        routing = None
        if sess.sound:
            routing = sound.verify_routing(sess.engine_pid or 0, sess.id)
        warnings = _warnings(req, found) + _run_by_its_script(sess)
        warnings += [n for n in (_campaign_save_note(req, sess), live_source,
                                 _dropped_seed(req, sess.switches), _hook_note(sess)) if n]
        _check_game_port(sess, warnings)
        if primed:
            warnings.append(primed)
        panel = web_panel(sess)
        if panel and not web_panel_up(sess, _WEB_PANEL_WAIT):
            # Not a failed launch: the game server is up; only its panel is not (QA SA-2/SL-2).
            warnings.append(f"web panel: the engine does not hold TCP port {sess.web_port} "
                            "(another program may); no login is reported")
            panel = None
    except HarnessError as e:
        _quote_heartbeat(e, sess)
        _keep_live_source(e, live_source)
        _abandon(sess.id, e)
        raise
    except OSError as e:
        err = HarnessError(EXIT_LAUNCH, f"launch failed: {e}", "see `fsoctl log <id>`")
        _keep_live_source(err, live_source)
        _abandon(sess.id, err)
        raise err from e
    except BaseException:
        _stop_on_cancel(sess.id)
        raise
    if sess.display_note:
        # The display choice's note (a fallback to Xvfb, unchecked or low video memory), so a slow
        # session explains itself.
        warnings.append(sess.display_note)
    return {"id": sess.id, "display": sess.display, "display_server": sess.display_server,
            "gl_renderer": sess.gl_renderer, "seed": sess.switches.get("seed"),
            "repeatability": _repeatability(sess),
            **found, "state": hb.get("state"),
            "bridge_refreshed": refreshed, "errors": hb.get("errors"),
            "last_error": hb.get("last_error"), "switches": hb.get("switches"),
            "warnings": warnings, "sound": routing, "match": sess.match,
            "role": sess.role, "port": sess.port, "web_panel": panel,
            "holder_pid": match.load(sess.match).holder_pid if sess.match else None}


def _repeatability(sess: session.Session) -> dict | None:
    """How far this session's results can repeat (features.repeatability); None for qtFRED."""
    if sess.kind != "game":
        return None
    # The launch's own scan when the record has it (issue #51): a scan made now would describe
    # whatever file is at that path today, not the engine that runs.
    feats = sess.switches.get("features")
    if not isinstance(feats, dict):
        feats = features.of(sess.engine)
    out = features.repeatability(sess.switches.get("seed"), sess.extra_args, feats,
                                 multiplayer=sess.role is not None)
    # The optional hooks this session was NOT handed, when its record holds a list: two runs
    # with different lists differ in which kinds of event record they can write, whatever the
    # builds do (a scan's miss in one, the build's reference in the other): compare warns.
    listed = sess.switches.get("hooks")
    if isinstance(listed, list):
        out["hooks_off"] = [h for h in features.hooks_for(sess.role) if h not in listed]
    if engine_file_changed(sess):
        out["notes"].append("the engine file changed since this session started; this note is "
                            "from the scan made at its launch")
    return out


def run_to_exit(req: LaunchRequest, timeout: float) -> session.Session:
    """Start a session that ends by itself (e.g. -pofspew) and wait (bounded) until it exits.

    Unlike launch() there is no readiness wait: such runs may exit before the bridge ever starts.
    Returns the final session record; on timeout the session is stopped and EXIT_TIMEOUT raised.
    """
    with contextlib.ExitStack() as held:        # the bridge, as in launch()
        sess, _refreshed = _start(req, held)
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                s = session.load(sess.id)
                if s.status in ("exited", "failed") or not scope.is_active(s.scope):
                    return session.load(sess.id)
                time.sleep(0.5)
        except BaseException:
            _stop_on_cancel(sess.id)
            raise
    stop(sess.id)
    raise HarnessError(EXIT_TIMEOUT, f"engine did not exit within {timeout:.0f}s",
                       "see `fsoctl log <id>`", {"id": sess.id})


def quit(sid: str, timeout: float = 30.0) -> dict:
    """Ask the engine to exit cleanly (bridge posts GS_EVENT_QUIT_GAME), wait, then stop.

    WHY not just stop(): stopping the scope kills Xvfb and the engine at once, so files the
    engine writes on shutdown (profiling.csv) end up empty. A clean exit flushes them.
    """
    sess = require_running(sid)
    res = channel.Channel(sess).send("quit", timeout=10, alive=lambda: alive(sess))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and alive(session.load(sid)):
        time.sleep(0.25)
    out = stop(sid)
    # the bridge looked before quitting (issue #32 QA FR-7); stop's own look found no engine
    if isinstance(res.get("closing_look"), dict):
        out["closing_look"] = _look_outcome(res["closing_look"])               # QA FR2-6
    return out


def require_running(sid: str) -> session.Session:
    """Return the session if its engine is running; else raise EXIT_ENGINE with exit info."""
    sess = session.load(sid)
    if not alive(sess):
        if _runs_out_of_sight(sess):
            # One of its processes still runs and its group is not found here: this login
            # cannot see it (a job's name is known only inside the login that made it).
            # "Not running, relaunch" would be wrong advice and a second engine.
            raise HarnessError(
                EXIT_ENGINE,
                f"session {sid} runs in another Windows login: this one cannot see its "
                "process group",
                "run the command from the login that started the session; `stop` works "
                "from here (it leaves a request in the run folder)")
        raise HarnessError(EXIT_ENGINE,
                           f"session {sid} is not running ({sess.status}, exit {sess.exit_info})",
                           f"run `fsoctl crash_report {sid}` or relaunch")
    return sess


def status(sid: str) -> dict:
    """Return the session record plus liveness, the latest bridge heartbeat, and its age.

    heartbeat_age_sec comes from the channel (contract C3: seconds since ready.json was written);
    stale is True when that age exceeds STALE_SEC (QA SL-10 / SF-5). The bridge rewrites the
    heartbeat after at most 30 frames or 1 s of frame time (fix-wave-2, group A), so a heartbeat
    older than STALE_SEC means frames have stopped: a hung or blocked engine. Both are None when
    the age is unknown.
    """
    sess = session.load(sid)
    hb = channel.Channel(sess).heartbeat()
    age = hb.get("age_sec") if hb else None
    network = _network_state(sess)
    record = {k: v for k, v in asdict(sess).items() if not k.startswith("web_")}
    # The login appears once, under web_panel, and only while this engine holds the panel's port
    # (QA SA-2/SA-4/CR-7).
    up = sess.role == "standalone" and network == "alive"
    out = {**record, "alive": alive(sess), "heartbeat": hb, "heartbeat_age_sec": age,
           # Where this session's pilot lives: the --pilot-source that continues its campaign
           # (on disk for a sandbox session, QA XFA-5 / CR-10). None for qtFRED.
           "pilot_source": (str(session.prefs_dir(sess) / "data" / "players")
                            if sess.kind == "game" else None),
           "stale": None if age is None else age > STALE_SEC, "match_network": network,
           "listening": listening(sess) if up else None,
           "web_panel": web_panel(sess) if up and web_panel_up(sess) else None}
    if network == "dead" and sess.status in ("starting", "running"):
        out["status"] = "dead-network"     # see _network_state
    return out


def _network_state(sess: session.Session) -> str | None:
    """Return "alive" | "dead" for a match session, None for an ordinary one.

    Spec section 5.6: the session record is not rewritten; the read says what the record cannot
    know. The MATCH record is written back once ("dead", one audit line) by match.observe. The
    engine may still be running: a member process holds the namespace until it exits, and its
    own scope can still stop it.
    """
    if not sess.match:
        return None
    return "alive" if match.alive(match.observe(match.load(sess.match))) else "dead"


def bridge_info(sid: str) -> dict:
    """Ask the running bridge what it read at startup (switches, eval opt-in, error count)."""
    sess = require_running(sid)
    return channel.Channel(sess).send("bridge_info", timeout=10, alive=lambda: alive(sess))


def _stop_scope_only(sid: str, not_found: HarnessError) -> dict:
    """Stop the scope of a session whose run folder is gone; re-raise `not_found` if none is left.

    WHY: a concurrent cleanup can delete a folder while its scope still runs (QA SL-2); launch's
    error path must still be able to stop it.
    """
    paths.session_dir(sid)            # raises EXIT_NOT_FOUND for something that is not an id
    unit = session.scope_name(sid)
    if scope.is_gone(unit):
        raise not_found
    scope.stop(unit)
    return {"id": sid, "status": "stopped", "exit_info": None,
            "runner_first": "skipped:run folder already removed",
            "note": "its run folder had already been removed"}


def _runner_is_ours(sess: session.Session) -> bool:
    """True when the recorded runner pid still is this session's runner: a process in the
    session's group (scope on Linux, job on Windows) and, where the record holds the runner's
    start time, one that started at that time.

    WHY check: runner_pid is a stored number; after the session ended it may belong to an
    unrelated process, which must never be signalled (plan B Review Focus 2). The start time
    is recorded by the Windows runner; a record without it rests on the group check alone.
    """
    pid = sess.runner_pid
    if not pid or not procs.in_group(pid, sess.scope):
        return False
    return sess.runner_start is None or procs.pid_start(pid) == sess.runner_start


# A whole look over 5,000 events took 1.6 s in a debug build (probe-results); the reply comes a
# frame later (QA FR-8). A bridge that has not written a heartbeat for channel.STALE_SEC (a hung
# or loading engine) is not asked at all (QA FR2-2).
_CLOSING_LOOK_SEC = 5.0


def _closing_look(sess: session.Session) -> str:
    """Ask a running game's bridge for its closing look before the engine is ended (issue #32
    item 11: a stop from the pause screen closes no mission, so the last second's goal and event
    changes were never compared; the bridge skips the look where the engine's own final look
    runs). Bounded by _CLOSING_LOOK_SEC. Returns what happened, for stop's reply (QA CR-7):
    "looked", "not needed: <why>", "skipped: <why>" or "failed: <why>". A failure never stops
    the stop (a hung engine, an older bridge without the command)."""
    if sess.kind != "game" or sess.status != "running":
        return "skipped: not a running game"     # "starting": no bridge to ask yet (QA CR-10)
    if not sess.switches.get("observe"):
        return "skipped: this bridge predates the event log"
    try:
        if not alive(sess):
            return "skipped: the engine is not running"
        ch = channel.Channel(sess)
        hb = ch.heartbeat()
        if hb is None or hb["age_sec"] > channel.STALE_SEC:
            return "skipped: the bridge is not answering (no fresh heartbeat)"
        res = ch.send("closing_look", timeout=_CLOSING_LOOK_SEC, alive=lambda: alive(sess))
    except Exception as e:      # deliberate: nothing here may keep a stop from running
        # (a scope query that times out raises subprocess errors, not only HarnessError; QA XFA-1)
        return f"failed: {e.message if isinstance(e, HarnessError) else e}"
    return _look_outcome(res)


def _look_outcome(res: dict) -> str:
    """stop's words for the bridge's closing_look reply (QA CR-7, FR-2, XFA-8)."""
    if res.get("failed"):
        return f"failed: {res['failed']}"          # the look raised (QA FR-2), not "not needed"
    if not res.get("looked"):
        return f"not needed: {res.get('why', 'nothing to look at')}"
    # the trace's loss is said whatever else is (issue #14 QA XFA-5, WP14-11)
    trace = ("; the trace's last checkpoints could not be written either"
             if res.get("trace_saved") is False else "")
    if res.get("full"):                                                      # QA FR2-4
        return ("looked; the on-disk event log was already full, so these records were not saved"
                + trace)
    if not res.get("saved", True):
        return "looked, but the event log could not be written" + trace
    if trace:
        return "looked, but the trace's last checkpoints could not be written"
    return "looked"


def _stop_runner_first(sess: session.Session) -> str:
    """Ask the session's runner to stop (procs.ask_stop: SIGTERM on Linux, a stop file on
    Windows) and wait (at most _RUNNER_EXIT_WAIT s) for it to exit.

    WHY: `systemctl stop` on the scope SIGTERMs Xvfb at the same moment as the engine. The engine
    then hit an X I/O error mid-frame, Xlib called exit(), and exit-time teardown aborted: every
    stop left a SIGABRT and a 12-34 MB core dump (2026-10-12; backtrace _XIOError -> exit ->
    nvgDeleteTexture -> free). The runner already ends things in the right order (it passes the
    stop to the engine, waits for it, and ends Xvfb last), so it is asked first; the scope stop
    that follows is the backstop for a runner that is gone, hung, or not ours.
    Returns what happened, for stop()'s result (QA CR-5/SL-4: the fallback must not be silent):
    "ok", "timeout", or "skipped:<why>". Any failure here leaves the scope stop to do the work.
    """
    pid = sess.runner_pid
    if not pid:
        return "skipped:no runner recorded"
    if not _runner_is_ours(sess):
        return "skipped:runner not running in the session's scope"
    skipped = procs.ask_stop(sess)
    if skipped:              # gone in the meantime, or not ours to signal: the backstop handles it
        return skipped
    deadline = time.monotonic() + _RUNNER_EXIT_WAIT
    # Bounded by the deadline. The scope check too: a pid reused outside the scope is not our
    # runner, so there is nothing more to wait for (QA CR-7).
    while time.monotonic() < deadline:
        if procs.gone(pid) or not procs.in_group(pid, sess.scope):
            return "ok"
        time.sleep(_RUNNER_POLL)
    sys.stderr.write(f"fsoctl: the runner of {sess.id} did not exit within "
                     f"{_RUNNER_EXIT_WAIT:.0f} s; stopping the scope (the engine may abort and "
                     "leave a core dump)\n")
    return "timeout"


def _stop_group(sess: session.Session, marker_left: bool) -> None:
    """Stop the session's process group: the backstop that ends whatever is left after the
    runner was asked (or everything, if the runner hung).

    When the stop fails and the marker was written, the error also says that the request
    is in the run folder: a live runner acts on it whatever this login may do to the group
    (round-2 CRF-4: the command reported a plain failure for a stop that was under way)."""
    try:
        scope.stop(sess.scope)
    except HarnessError as e:
        # Only where the runner is asked by the marker (Windows). The Linux runner acts on
        # a signal and the marker only labels the cause, so the sentence would be untrue
        # there (round-2 STF-5).
        if not marker_left or platform.NAME != "windows":
            raise
        left = "a stop request was left in the session's run folder; a live runner acts on it"
        raise HarnessError(e.code, e.message, f"{e.hint}; {left}" if e.hint else left,
                           details=e.details) from e


def stop(sid: str) -> dict:
    """Stop a session's scope (idempotent) and mark it stopped; keep the run folder.

    Creates the stop marker first, so the runner (which gets SIGTERM from this stop) records
    ended_by "stop". The runner is asked first and the scope stopped after it (see
    _stop_runner_first: stopping the scope alone took Xvfb away under a running engine).
    A session that already ended keeps its status and exit_info. The run
    folder can vanish at any point (a concurrent cleanup, QA YK-3); the scope is stopped anyway.
    """
    try:
        sess = session.load(sid)
    except HarnessError as e:
        if e.code != EXIT_NOT_FOUND:
            raise
        return _stop_scope_only(sid, e)
    # Before the marker: on Windows the runner closes the engine as soon as it sees it (QA CR-3)
    closing_look = _closing_look(sess)
    marker_error = None
    try:
        (session.run_dir(sess) / session.STOP_MARKER).touch()
    except FileNotFoundError:
        return _stop_scope_only(sid, HarnessError(EXIT_NOT_FOUND, f"no session {sid}",
                                                  "use `fsoctl list`"))
    except OSError as e:
        # The marker tells the runner this is a requested stop. Failing to write it must not
        # cancel the stop (cross-family review XFK-2, round-2 SAF-3): the group is stopped
        # below all the same, and the reply says the marker is missing.
        marker_error = e.strerror or str(e)
    # Asked BEFORE anything is stopped (round-2 STF-2): where this login sees the group, its
    # own stop below is the whole answer, and a process caught in its last moment after a
    # forced end must not read as "runs in another login". Only where group names are per
    # login can a group be out of sight at all.
    out_of_sight = platform.GROUPS_PER_LOGIN and scope.is_gone(sess.scope)
    runner_first = _stop_runner_first(sess)
    _stop_group(sess, marker_left=marker_error is None)
    # Not seen here, and its runner runs: a session of another login (_gone).
    unseen = out_of_sight and _runner_known_alive(sess)
    if unseen and marker_error:
        # Nothing was left for that runner and nothing here could be stopped (round-2 STF-3).
        raise HarnessError(
            EXIT_ENGINE,
            f"the stop request could not be left in session {sid}'s run folder "
            f"({marker_error}), and this Windows login cannot see its process group",
            "stop it from the login that started the session")
    if out_of_sight and not unseen and _engine_known_alive(sess):
        # No runner to read the stop request, and the group's stop reached nothing: the
        # engine runs on. Saying "stopped" would be false, and marking the record would
        # hide the engine from the login that can end it (cross-family review XFA-1).
        raise HarnessError(
            EXIT_ENGINE,
            f"session {sid}'s engine (pid {sess.engine_pid}) still runs: its runner is gone "
            "and this Windows login cannot see its process group to end it",
            "run `fsoctl stop` or `fsoctl cleanup` from the login that started the session")
    sink_error = None
    if sess.sound_module is not None:
        # After the engine is gone: its streams go with it (node.dont-reconnect would leave them
        # silent anyway). A recorder still on the monitor without that property would be moved
        # to the desktop's audio, so recorders stop first (README "Sound").
        sink_error = sound.remove_sink(sess.sound_module, sid)

    if unseen:
        # The runner was asked through the marker and does the stopping; it writes the
        # record ("stopped", ended_by "stop") when it has. Marking the record here would say
        # "stopped" before it is true, and for good if that runner were stuck (round-2 CRF-3).
        return {"id": sid, "status": sess.status, "exit_info": sess.exit_info,
                "runner_first": "asked", "closing_look": closing_look,
                "note": "this login cannot see the session's process group (it was started "
                        "from another Windows login); the stop request was left in its run "
                        "folder, and its runner closes the engine (it allows 20 s for that, "
                        "then ends it by force); `status` shows when it has"}

    def apply(s: session.Session) -> None:
        if s.status in ("starting", "running"):
            s.status = "stopped"
            if s.ended_by is None:
                s.ended_by = "stop"
    try:
        sess = session.update(sid, apply)
    except (HarnessError, OSError) as e:
        if isinstance(e, HarnessError) and e.code != EXIT_NOT_FOUND:
            raise
        # The group is ended either way, so this stays a "stopped" answer. Only a record that
        # is gone means the folder was removed; anything else (a disk or permission fault) is
        # said as what it is, so nobody goes looking for a deleted folder that is still there.
        gone = isinstance(e, (HarnessError, FileNotFoundError))
        note = ("its run folder was removed while it was being stopped" if gone else
                f"the session was stopped, but its record could not be updated ({e})")
        return {"id": sid, "status": "stopped", "exit_info": None, "runner_first": runner_first,
                "closing_look": closing_look,
                "note": note}
    out = {"id": sid, "status": sess.status, "exit_info": sess.exit_info,
           "runner_first": runner_first, "closing_look": closing_look}
    if marker_error:
        out["note"] = (f"the stop marker could not be written ({marker_error}); the process "
                       "group was stopped directly")
    if sink_error:
        out["sound_sink_error"] = sink_error + " (`fsoctl cleanup` retries)"
    return out


def sessions_in_match(mid: str) -> list[session.Session]:
    """Return the sessions launched into match `mid` (the `match` field; None for ordinary ones)."""
    return [s for s in session.list_sessions() if getattr(s, "match", None) == mid]


def remove_match(mid: str) -> dict:
    """Stop every session in the match (normal stop path, runner first), then end the holder.

    WHY sessions first (spec section 5.6): an engine must never outlive its network. (A member
    process keeps the namespace alive on its own and could still be entered through its pid; the
    point is bookkeeping and the agent's view, not kernel reachability.) WHY a short critical
    section (QA SL-4/CR-1/TA-8): the launch lock makes "removing" visible to a concurrent launch
    before the holder dies, so no engine is born into a network being removed; the stops run
    OUTSIDE the lock because one can take 30 s and would starve every other launch. WHY continue
    past a failed stop (QA SA-6/SL-12): a scope that survived SIGKILL is stuck in the kernel
    either way; the holder still ends and the failure is reported.
    """
    with session.file_lock(paths.runtime_root() / "launch.lock", _LOCK_WAIT):
        m = match.load(mid)
        if m.status in ("alive", "dead"):
            m.status = "removing"
            match.save(m)
        targets = [s for s in sessions_in_match(mid) if s.status in ("starting", "running")]
    stopped, failed = [], []
    for s in targets:
        try:
            stop(s.id)
            stopped.append(s.id)
        except HarnessError as e:
            failed.append({"id": s.id, "error": e.message})
    match.end_holder(m)
    return {"id": mid, "stopped": stopped, "failed": failed, "status": "removed"}


def list_all() -> dict:
    """Return a short line per session."""
    rows = []
    for s in session.list_sessions():
        status = s.status
        if s.status in ("starting", "running") and _network_state(s) == "dead":
            status = "dead-network"          # same read-time rule as status() (QA TA-4)
        rows.append({"id": s.id, "kind": s.kind, "status": status, "alive": alive(s),
                     "mission": s.mission, "campaign": s.switches.get("campaign"),
                     "renderer": s.renderer, "role": s.role,
                     "network": s.network,
                     "match": s.match})
    return {"sessions": rows}


def _removable(s: session.Session, now: float, older_than: float) -> bool:
    """True if a session's run folder may be deleted: old enough, and nothing of it still runs.

    Kept (QA SL-2): a "starting" record younger than _STARTING_GRACE (its launch may be between
    creating it and starting its scope), and any session whose scope is not fully gone (a
    "deactivating" scope's engine can still be writing into the folder).
    """
    if now - s.created < older_than:
        return False
    if s.status == "starting" and now - s.created < _STARTING_GRACE:
        return False
    return _gone(s)


def _cleanup_side_folders(now: float, older_than: float, kept: list[session.Session],
                          failed: list[dict]) -> list[str]:
    """Delete shadows/<x> and fred-missions/<x> folders older than max(`older_than`,
    _SIDE_MIN_AGE) that no kept session uses (as its working folder or its mission's folder);
    return the deleted paths.

    WHY the floor (fix-wave-2 R4): a verb creates its shadow folder or mission copy BEFORE its
    session exists, and the folder is only referenced once the session is saved (after a wait
    of up to a minute on launch.lock); after the run, docs/frame_stats read their output from it
    after the session has stopped. Every such window is far shorter than an hour.

    Only folder names the harness itself makes (8 hex digits) are touched, and never a symlink.
    shutil.rmtree removes the links inside a shadow folder without following them into FS2PATH.
    """
    refs = {os.path.realpath(s.cwd) for s in kept if s.cwd}
    refs |= {os.path.realpath(os.path.dirname(s.mission)) for s in kept
             if s.mission and os.path.isabs(s.mission)}
    removed = []
    for kind in _SIDE_FOLDERS:
        base = paths.runtime_root() / kind
        entries = sorted(base.iterdir()) if base.is_dir() else []
        for d in entries:
            if not _SIDE_NAME.match(d.name) or d.is_symlink() or not d.is_dir():
                continue
            if (os.path.realpath(d) in refs
                    or now - d.stat().st_mtime < max(older_than, _SIDE_MIN_AGE)):
                continue
            try:
                shutil.rmtree(d)
                removed.append(str(d))
            except OSError as e:
                failed.append({"path": str(d), "error": str(e)})
    return removed


def _cleanup_sandbox_orphans(now: float, older_than: float, kept: list[session.Session],
                             failed: list[dict]) -> list[str]:
    """Remove sandbox prefs folders (<sandbox root>/s<8 hex>) whose session record is gone
    (QA CR3-2: the records live on the /run/user tmpfs and vanish at a reboot, the folders on
    disk do not). Kept: a folder a kept session uses, one whose scope still exists, and one
    younger than `older_than` (by its own modification time). Removed through safefs, never
    following a link; returns the removed paths."""
    root = paths.sandbox_root()
    used = {Path(s.prefs_root).parent for s in kept if s.prefs_root}
    removed = []
    for name in sorted(os.listdir(root)):     # bounded: one entry per session ever sandboxed
        folder = root / name
        if not paths.is_session_id(name) or folder in used or folder.is_symlink():
            continue
        if (now - folder.lstat().st_mtime < older_than
                or not scope.is_gone(session.scope_name(name))):
            continue
        try:
            safefs.remove_tree(root, name)
            removed.append(str(folder))
        except OSError as e:
            failed.append({"path": str(folder), "error": str(e)})
    return removed


def cleanup(older_than_sec: float = 0) -> dict:
    """Delete run folders of finished sessions at least `older_than_sec` old, and old shadow and
    fred-missions folders no remaining session uses.

    Returns {"removed": [ids], "removed_folders": [paths], "failed": [{path, error}],
    "removed_sinks": [names], "kept_sinks": [names]} (session sound sinks); a folder
    that cannot be deleted is reported, not fatal. Runs under launch.lock (R4), so no launch is
    between staging and saving its session while cleanup decides what is unreferenced.
    """
    with session.file_lock(paths.runtime_root() / "launch.lock", _LOCK_WAIT):
        return _cleanup_locked(older_than_sec)


def _cleanup_sinks(kept: list[session.Session], failed: list[dict]) -> dict:
    """Unload this runtime root's session sinks whose session is not starting or running (it
    exited by itself, a stop could not reach the sound server, fsoctl crashed).

    Returns {"removed_sinks": [names], "kept_sinks": [names a recorder still captures]}. Other
    roots' sinks are never touched (sound.orphan_sinks). A machine without pactl has no sinks,
    so that case is silent; any other pactl failure is reported in `failed`. The caller holds
    launch.lock, so a session of this root between create_sink and its scope is "starting".
    """
    out: dict = {"removed_sinks": [], "kept_sinks": []}
    if platform.NAME != "linux":
        # Sound sessions exist only on Linux so far (--sound is refused elsewhere: Plan E),
        # so there is no sink to find, and the code that asks the sound server is Linux's.
        return out
    live = {s.id for s in kept if s.status in ("starting", "running")}
    try:
        orphans, out["kept_sinks"] = sound.orphan_sinks(live)
    except sound.PactlMissing:
        return out
    except HarnessError as e:
        failed.append({"path": "pulse sinks", "error": e.message})
        return out
    for module, name in orphans:
        err = sound.remove_sink(module, name.rsplit("_", 1)[1])
        if err:
            failed.append({"path": f"pulse sink {name}", "error": err})
        else:
            out["removed_sinks"].append(name)
    return out


def _ended_cleanly(s: session.Session) -> bool:
    """True if a run ended with nothing for crash_report to explain: stopped through `stop`, or
    the engine exited by itself with code 0. Anything else counts as crashed: a signal or non-zero
    code, a runtime/memory/disk limit, a "failed" launch, or a record whose scope vanished before
    its end was written (still "starting"/"running").

    Known gap: a launch that failed while its engine still ran (ready timeout, wrong renderer) is
    ended by _abandon through stop(), so it reads as a clean stop. So does a Windows session
    whose runner was lost, if a stop was ever asked of it: the cleanup that ends it finds the
    stop marker and records a stop (_end_unattended; round-2 STFB-3).
    """
    if s.status == "stopped":
        return True
    return (s.status == "exited" and s.ended_by == "exit"
            and (s.exit_info or {}).get("returncode") == 0)


def _holds(s: session.Session, path: str) -> bool:
    """True if `path` lies in the session's run folder or its prefs folder (links resolved)."""
    return any(_inside(path, folder) for folder in (session.run_dir(s), session.prefs_dir(s)))


def _auto_cleanup(keep: str | None = None) -> None:
    """Run cleanup's body with AUTO_CLEAN_AGE / AUTO_CLEAN_CRASHED_AGE; the caller holds
    launch.lock (_start).

    WHY at launch (2026-11-14: 929 finished run folders, 4.6 GB, filled the /run/user tmpfs over
    five days because only a manual `cleanup` deleted them): with no daemon, launch is the one
    moment run folders are made, so their number stays bounded by about a day of launches. WHY
    before _prepare: the session being launched has no record yet, so it can never be picked.
    A failure never fails the launch: it is printed on stderr and the next launch retries.
    `keep`: the launch's --pilot-source. The session it lies in is spared, or a resume from a
    day-old run would delete its own save just before copying it (QA XFA-4 / XFN-3).
    """
    try:
        out = _cleanup_locked(AUTO_CLEAN_AGE, AUTO_CLEAN_CRASHED_AGE, keep=keep)
    except (HarnessError, OSError) as e:
        msg = e.message if isinstance(e, HarnessError) else str(e)
        sys.stderr.write(f"fsoctl: automatic cleanup failed: {msg}\n")
        return
    for f in out["failed"]:
        if f.get("said"):            # _end_unattended wrote its own line already
            continue
        sys.stderr.write(f"fsoctl: automatic cleanup could not remove {f['path']}: "
                         f"{f['error']}\n")


def _runner_known_gone(sess: session.Session) -> bool:
    """True only when it is known that the session's recorded runner no longer runs: no
    process has its pid, or the process that has it now started at another time (the pid was
    reused). False when no runner is recorded and when the OS will not say: a lookup that
    failed is never read as "gone" (a healthy session started at another privilege level
    may fail every lookup; whether it does was not measured)."""
    return _known_gone(sess.runner_pid, sess.runner_start)


def _unattended(s: session.Session, now: float) -> str | None:
    """Why nothing looks after a session's process group any more, as the word recorded in
    ended_by, or None when the session is attended or nothing of it runs.

    "abandoned_start": still "starting" after _STARTING_GRACE with something running: a
    launch that was killed after it made the group (plan B Review Focus 1). The runner sets
    "running" the moment it has started the engine, seconds after launch.
    "runner_lost": a runner was recorded and is known to be gone (_runner_known_gone) while
    the group still has processes: the runner was ended from outside or crashed, or it
    recorded a normal end and left with a child of the engine still running.
    The runner is looked at first and the group second: the other way round, a runner in the
    last moment of a normal exit would be seen gone with a group that was only just active.
    """
    if s.status == "starting" and now - s.created >= _STARTING_GRACE:
        return None if scope.is_gone(s.scope) else "abandoned_start"
    if _runner_known_gone(s) and not scope.is_gone(s.scope):
        return "runner_lost"
    return None


def _end_unattended(now: float) -> list[dict]:
    """End the process group of every session nothing looks after (_unattended), and record
    that it was done.

    Only where the OS does not end a group at its time limit (platform.GROUP_TIME_LIMIT is
    False: Windows). There the runner is the only thing that ends an engine at its runtime
    limit or on a stop request, and a group with no runner would hold its job, its desktop,
    a session slot and its run folder for good. On Linux the scope's RuntimeMaxSec ends it,
    and this is not called.

    Acts only on what it found: a recorded runner known to be gone, or a start abandoned for
    two minutes, with the group still active. Each time it says so on stderr and in the
    audit log. The record is changed only if it has no end yet (status "starting" or
    "running" becomes "failed" with ended_by saying which rule, or "stopped" / "stop" when
    a stop request is in its run folder: the marker is never removed, so this also holds
    for a stop that was refused from another login; the audit line keeps the rule's name);
    a run that already recorded its end keeps it, and only its leftover processes are
    ended. One group that cannot be ended is reported and the others are still handled.
    The stop is given no
    polite wait (on Windows that shortens the wait for the job to empty): this runs under
    the launch lock.
    """
    not_ended: list[dict] = []
    for s in session.list_sessions():
        why = _unattended(s, now)
        if why is None:
            continue
        try:
            scope.stop(s.scope, 0)
        except HarnessError as e:
            sys.stderr.write(f"fsoctl: could not end session {s.id}, which nothing looks "
                             f"after ({why}): {e.message}\n")
            not_ended.append({"path": str(session.run_dir(s)), "said": True,
                              "error": f"could not end its process group, which nothing "
                                       f"looks after ({why}): {e.message}"})
            continue
        what = ("never finished starting" if why == "abandoned_start"
                else "its runner is gone and its process group was still running")
        sys.stderr.write(f"fsoctl: session {s.id}: {what}; ended its process group\n")
        unended = s.status in ("starting", "running")
        # A stop in flight has left its marker: this end is that stop's, whoever got to the
        # group first, and is recorded as one (round-2 STF-6).
        asked = (session.run_dir(s) / session.STOP_MARKER).exists()

        def mark(rec: session.Session, why: str = why, asked: bool = asked) -> None:
            if rec.status in ("starting", "running"):
                rec.status = "stopped" if asked else "failed"
                if rec.ended_by is None:
                    rec.ended_by = "stop" if asked else why
        try:
            session.update(s.id, mark)
            session.audit(s, "cleanup", f"ended the process group ({why})" if unended
                          else f"ended leftover processes of a run that had ended ({why})")
        except (HarnessError, OSError) as e:     # the folder can go at any moment (a stop)
            sys.stderr.write(f"fsoctl: could not record the end of session {s.id}: {e}\n")
    return not_ended


def _cleanup_locked(older_than_sec: float, crashed_older_than_sec: float | None = None,
                    keep: str | None = None) -> dict:
    """cleanup()'s body; the caller holds launch.lock. With `crashed_older_than_sec`, a session
    that did not end cleanly (_ended_cleanly) is kept until it is at least that old. A session
    whose run or prefs folder holds the path `keep` is kept (_auto_cleanup)."""
    removed, kept, failed = [], [], []
    now = time.time()
    if not platform.GROUP_TIME_LIMIT:
        # In the answer as well as on stderr (cross-family review XFA-4): the MCP server
        # passes on the JSON and drops stderr.
        failed += _end_unattended(now)
    for s in session.list_sessions():
        if keep and _holds(s, keep):
            kept.append(s)
            continue
        # The crash check first: it is a field read, _removable asks systemd.
        if ((crashed_older_than_sec is not None and now - s.created < crashed_older_than_sec
                and not _ended_cleanly(s))
                or not _removable(s, now, older_than_sec)):
            kept.append(s)
            continue
        try:
            # Through safefs, which makes each folder 0700 before reading it and never follows a
            # link: an engine can chmod 000 a folder it writes, and rmtree then fails, leaving
            # the space used (QA AT2-2). The sandbox prefs folder on disk goes first, so a
            # failure there keeps the record and the next cleanup retries.
            if s.prefs_root:          # the stored location, not a rebuilt one (QA CR3-3)
                folder = Path(s.prefs_root).parent
                safefs.remove_tree(folder.parent, folder.name)
            # Tried again for a short, bounded time where a file in use refuses to be
            # deleted (Windows). Measured on CI's Windows machine, 2026-11-17 (run
            # 44083251849): the cleanup that had just ended a session's processes got
            # "in use" (error 32) for its runner.log. The job was already empty, the
            # engine's process not yet ended; 16 ms later the folder could be removed. In
            # that run the record was still there (the log was met before it), so the next
            # cleanup would have removed the folder. A busy file met after the record has
            # been deleted leaves a folder no later cleanup returns to (round-2 STF-7): for
            # that case this is the only second try. A folder whose file stays in use costs
            # a cleanup about a second, then is reported as before.
            session._while_busy(lambda sid=s.id: safefs.remove_tree(paths.runtime_root(), sid))
            removed.append(s.id)
        except OSError as e:
            failed.append({"path": str(session.run_dir(s)), "error": str(e)})
            kept.append(s)
    folders = _cleanup_side_folders(now, older_than_sec, kept, failed)
    folders += _cleanup_sandbox_orphans(now, older_than_sec, kept, failed)
    sinks = _cleanup_sinks(kept, failed)
    # After the session pass, so a match whose last session was just removed goes in the same
    # run. A dead or removed match with no session left is just a folder; same age rule.
    for m in match.list_matches():
        if (match.alive(match.observe(m)) or sessions_in_match(m.id)
                or now - m.created < older_than_sec):
            continue
        try:
            shutil.rmtree(paths.match_dir(m.id))
            removed.append(m.id)
        except OSError as e:
            failed.append({"path": str(paths.match_dir(m.id)), "error": str(e)})
    return {"removed": removed, "removed_folders": folders, "failed": failed, **sinks}


# ---- command line ----------------------------------------------------------------------------

def _parse_res(text: str) -> tuple[int, int]:
    """Parse "WxH" into two positive ints; raise EXIT_USAGE otherwise."""
    try:
        w, h = (int(x) for x in text.lower().split("x"))
    except ValueError as e:
        raise HarnessError(EXIT_USAGE, f"bad resolution {text!r}", "use WxH, e.g. 1280x720") from e
    if w <= 0 or h <= 0:
        raise HarnessError(EXIT_USAGE, f"bad resolution {text!r}", "use WxH, e.g. 1280x720")
    return w, h


def _parse_pilot(text: str) -> tuple[str, str]:
    """Parse "chooser" | "existing:NAME" | "create:NAME" into (mode, name)."""
    mode, _, name = text.partition(":")
    if mode == "chooser" and not name:
        return mode, "HarnessPilot"
    if mode in ("existing", "create") and name:
        return mode, name
    raise HarnessError(EXIT_USAGE, f"bad --pilot {text!r}",
                       "use chooser, existing:NAME or create:NAME")


def _default_binary(qtfred: bool) -> str:
    """Return $QTFRED_BIN or $FSO_BIN; raise EXIT_USAGE when it is not set."""
    var = "QTFRED_BIN" if qtfred else "FSO_BIN"
    value = os.environ.get(var)
    if not value:
        raise HarnessError(EXIT_USAGE, f"no binary given and {var} is not set",
                           f"pass --binary or export {var}")
    return value


def _configure_launch(p: argparse.ArgumentParser) -> None:
    """Add the launch flags (they mirror LaunchRequest)."""
    p.add_argument("--binary", help="engine or qtFRED binary (default $FSO_BIN / $QTFRED_BIN)")
    p.add_argument("--qtfred", action="store_true", help="launch qtFRED instead of the game")
    p.add_argument("--mission", help="mission file, e.g. SM1-01.fs2 (skips the main hall)")
    p.add_argument("--campaign", help="campaign file, e.g. FreeSpace2.fc2: start its current "
                   "mission from the main hall (needs --pilot create:NAME or existing:NAME)")
    p.add_argument("--mods", default="", help="comma-separated mod folders, e.g. MVPS-4.7.3")
    p.add_argument("--vulkan", action="store_true", help="use the Vulkan renderer")
    p.add_argument("--display", choices=display.CHOICES, default="auto",
                   help="virtual display: weston (GPU), xvfb (software, identical pixels) or "
                        "auto (weston when it can run here)")
    p.add_argument("--res", default="1280x720", help="window size WxH")
    p.add_argument("--skip-movies", action="store_true")
    p.add_argument("--pilot", default="chooser", help="chooser | existing:NAME | create:NAME")
    p.add_argument("--pilot-source", help="data/players folder to copy an existing pilot from")
    p.add_argument("--dismiss-popups", action="store_true")
    p.add_argument("--skip-command-briefing", action="store_true")
    p.add_argument("--skip-briefing", action="store_true")
    p.add_argument("--interactive", action="store_true", help="do not pass -noninteractive")
    p.add_argument("--allow-eval", action="store_true", help="allow free-form lua/post_event")
    p.add_argument("--runtime", type=int, default=1800, help="hard runtime limit in seconds")
    p.add_argument("--ready-timeout", type=float, default=240.0)
    p.add_argument("--match", help="multiplayer: the match id from `fsoctl match create`")
    p.add_argument("--role", choices=ROLES, help="multiplayer: standalone | host | client")
    p.add_argument("--port", type=int, help="multiplayer: local UDP port (default: next free)")
    p.add_argument("--connect", help="client: server IP:PORT (default: the match's live server)")
    p.add_argument("--game-name", help="host/standalone: game name (default: the match id)")
    p.add_argument("--closed", action="store_true", help="host: start the game closed")
    p.add_argument("--wait-for-players", type=int, metavar="N",
                   help="with --mission on a host or a standalone game's first client: start only "
                        "once N players are in (this one included, the standalone not)")
    p.add_argument("--network", choices=NETWORKS, default=None,
                   help="real: the machine's network, as the stock game (default); private: "
                        "own loopback-only network; sandbox: private plus a bwrap sandbox "
                        "(no home, game data read-only, no mod linked from outside FS2PATH "
                        "unless listed, see README; OpenGL only, no --sound)")
    p.add_argument("--sound", action="store_true",
                   help="play audio into the session's own null sink (named in the result's "
                        "sound.sink; record <sink>.monitor); default: -nosound")
    p.add_argument("--visible", action="store_true",
                   help="Windows: run on your desktop instead of a hidden one (the window "
                        "appears and can take focus)")
    p.add_argument("--renderdoc", action="store_true",
                   help="attach RenderDoc (with --vulkan), for capture_frame and explain_pixel; "
                        "the game runs slower")
    p.add_argument("--seed", type=int, default=None,
                   help="the engine's -seed (1..2147483647); 0 = none; default: a random one "
                        "where the build takes -seed, recorded so replay and compare reuse it")
    p.add_argument("extra", nargs="*", help="extra engine arguments, after --")


@register("launch", "start a game or qtFRED session and wait until it is ready", _configure_launch)
def _cli_launch(args: argparse.Namespace) -> dict:
    """Build a LaunchRequest from CLI flags and launch it."""
    width, height = _parse_res(args.res)
    mode, name = _parse_pilot(args.pilot)
    kind = "qtfred" if args.qtfred else "game"
    # Before a program is even looked for (QA Plan B, TA-10): with QTFRED_BIN unset the
    # editor refusal was never reached.
    _refuse_unavailable(LaunchRequest(binary="", kind=kind, sound=args.sound, match=args.match,
                                      role=args.role, network=args.network, display=args.display))
    req = LaunchRequest(
        binary=args.binary or _default_binary(args.qtfred), mission=args.mission,
        mods=[m for m in args.mods.split(",") if m], renderer="vulkan" if args.vulkan else "opengl",
        width=width, height=height, skip_movies=args.skip_movies, pilot_mode=mode,
        pilot_name=name, pilot_source=args.pilot_source, dismiss_popups=args.dismiss_popups,
        skip_command_briefing=args.skip_command_briefing, skip_briefing=args.skip_briefing,
        noninteractive=not args.interactive, allow_eval=args.allow_eval, extra_args=args.extra,
        kind=kind, runtime_sec=args.runtime,
        ready_timeout=args.ready_timeout, match=args.match, role=args.role, port=args.port,
        connect=args.connect, game_name=args.game_name, closed=args.closed,
        wait_for_players=args.wait_for_players,
        network=args.network, sound=args.sound, visible=args.visible, display=args.display,
        seed=args.seed, campaign=args.campaign, renderdoc=args.renderdoc)
    # The update notice is asked for HERE, before a session exists, and only for `fsoctl launch`:
    # the check can wait on the network, and a cancel during that wait must have nothing to leak
    # (inside launch() it would come after the engine is up, outside launch's own cleanup); and
    # the verbs that launch for their own purposes (validate, compare, replay ...) must neither ask
    # GitHub nor use up the day's one notice, which belongs to a launch someone asked for.
    notice = update.launch_notice(VERSION)
    reply = launch(req)
    if notice and update.mark_shown():      # file work only; unrecorded = not shown, never repeated
        reply["warnings"].append(notice)
    return reply


def _configure_id(p: argparse.ArgumentParser) -> None:
    """Add the session id positional."""
    p.add_argument("id", help="session id from `fsoctl launch` or `fsoctl list`")


@register("status", "show a session's record, liveness and bridge heartbeat", _configure_id)
def _cli_status(args: argparse.Namespace) -> dict:
    """CLI wrapper for status()."""
    return status(args.id)


@register("stop", "stop a session (idempotent); keeps its run folder", _configure_id)
def _cli_stop(args: argparse.Namespace) -> dict:
    """CLI wrapper for stop()."""
    return stop(args.id)


@register("list", "list sessions", lambda p: None)
def _cli_list(args: argparse.Namespace) -> dict:
    """CLI wrapper for list_all()."""
    return list_all()


def _configure_cleanup(p: argparse.ArgumentParser) -> None:
    """Add the cleanup age filter."""
    # 600 s like the MCP tool (QA YK-5): with 0, a plain `fsoctl cleanup` deleted the run folder
    # of a session that had just failed, with the logs crash_report needs.
    p.add_argument("--older-than", type=float, default=600, help="seconds since launch")


@register("cleanup", "delete run folders of sessions that are not running", _configure_cleanup)
def _cli_cleanup(args: argparse.Namespace) -> dict:
    """CLI wrapper for cleanup()."""
    return cleanup(args.older_than)
