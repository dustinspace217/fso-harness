#!/usr/bin/env python3
"""MCP server for the FSO harness: one tool per fsoctl verb (except `update`), nothing more.

WHY stateless: every tool runs `python -m fsoctl --json <verb> ...` and returns what it printed.
The server holds no sessions and no connections, so if this process ends (MCP servers do not
outlive their client), nothing is lost: sessions live in their systemd scopes and runtime files,
and any later call, from any agent or the plain CLI, picks them up. Same design as an earlier
harness of mine for another engine.

Errors are returned, never raised: the CLI's JSON (code, message, hint) is what tells an agent
what to try next.

Argument order matters. Every tool builds its command as: verb, options (always `--name=value`),
then `--`, then positional values. WHY: a positional value that starts with "-" (scrolling down
is `-3` clicks, a log regex like `-ERR`, Lua code like `--[[x]]`) would otherwise be read by
argparse as an unknown option (QA TA-5). After `--`, argparse treats everything as positional.

Timeouts: each tool's limit is derived from the verb's own internal waits plus a margin, so the
server never gives up while fsoctl is still inside a bounded wait. If the limit is reached anyway,
fsoctl gets SIGTERM first (it turns that into a normal exit so its cleanup can stop sessions it
started; QA SF-13/SL-9) and SIGKILL only if it has not exited TERM_GRACE_SEC later.
On Windows the request is Ctrl-Break, which needs a console shared with fsoctl (see _exec).
"""
import ctypes
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

# MCP SDK 2.0: the high-level server is mcp.server.MCPServer (1.x called it FastMCP); checked
# against the installed 2.0.0 package (mcp/setup.sh pins it).
from mcp.server import MCPServer
from mcp.server.mcpserver import Image

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
# Loaded only to confirm the package imports from this checkout (fails fast at startup).
importlib.import_module("fsoctl.errors")

DEFAULT_TIMEOUT = 90
# Time fsoctl gets to clean up after SIGTERM before SIGKILL. Must cover a stop of the session
# it started: up to 25 s for the runner (launcher._RUNNER_EXIT_WAIT), then the scope's 20 s
# polite stop and 10 s kill wait, then status polls (QA SL2-1; raised for runner-first stop,
# QA CR-1/SL-2/TA-4), then a --sound session's sink unload (sound.REMOVE_WORST_SEC, 30 s).
# tests/mcp_check.py checks the sum.
TERM_GRACE_SEC = 90
INLINE_IMAGE_MAX_BYTES = 16 * 1024 * 1024
_WINDOWS = sys.platform == "win32"
# Windows process-creation flags (WinBase.h) and the console event that asks fsoctl to stop
# (WinCon.h). Named here because Python's subprocess and signal modules have them on Windows
# only, and tests/mcp_check.py runs this logic on every OS.
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_CTRL_BREAK_EVENT = 1
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

# Loaded by Claude Code at session start for every connected server (truncated at 2,048
# characters, so the first lines carry the most). Its job is the one thing agents miss most: a
# mission can be tested by script, not by flying it (QA follow-up, Dustin 2026-10-12).
INSTRUCTIONS = """\
fso-harness drives the FreeSpace Open engine and the qtFRED mission editor headlessly:
build an engine change, launch a mission, read and change game state, wait for events, compare
builds or renderers, validate a mod, read a crash, edit a mission.

Fastest: test a mission or a change by SCRIPT, not by flying: launch with
allow_eval=true and every skip_* flag, wait_for state GS_STATE_GAME_PLAY, autopilot on, time
compression up, then use sexp (eval to ask, run to make anything happen that a mission event
could) and lua (the build's API: api_docs) while wait_for pins goals, events and ship
deaths. Watch: advance (run N s, pause, report), sitrep, events, summary. Launches take a
seed; replay and diverge compare runs. Recipes: tool guide (guide watch) or
/fso-harness:playtest_mission, test_engine_change, check_mod, compare_builds, read_crash,
reproduce_multiplayer_bug. Multiplayer: match_create, then launch with match + role
(standalone|host|client).

Rules the tools enforce: lua, post_event and Lua-running sexps need allow_eval (audited); event
and ship names must exist and may not contain " ! ( ); sexps are capped below 8000 bytes;
qtFRED only edits a copy of a mission; write mods into a scratch_mod, never the game folder.
Every call returns JSON; on failure read message and hint. Exit codes: 5 timeout (the message
says if it ran), 6 engine gone (crash_report), 7 refused, 8 Lua error, 9 the work
failed. Always stop sessions you started.

Lua can crash the engine (a bad name or argument aborts it; pcall does NOT catch that):
the lua tool refuses unknown library functions (ba.x...) and colon calls on the no-self
control_info functions (use a dot: ci.useButtonControl(-1, "X")) when api_docs is cached
(reply field lua_check). It sees few handle types:
compare handles with getSignature(), read ship-only fields only after getBreedName() == "Ship"
(a Target or HomingObject can be a missile), and check handle methods in api_docs scripting.lua.
Flying from Lua: guide fly (time compression 100 while a controller flies)."""

mcp = MCPServer("fso-harness", instructions=INSTRUCTIONS)


def _has_console() -> bool:
    """True when this server process has a console, with or without a window (Windows only).
    GetConsoleCP answers 0 only for a process with no console at all (measured in the VM:
    437 with a console window and with a windowless console, 0 for a detached process)."""
    return bool(ctypes.windll.kernel32.GetConsoleCP())


def _ask_to_stop(proc: subprocess.Popen, shares_console: bool) -> bool:
    """Ask a timed-out fsoctl to stop so that its cleanup runs. Returns False when there is
    no way to ask; the caller then ends it at once instead of waiting out the grace.

    Linux: SIGTERM. Windows: the console event Ctrl-Break, which fsoctl receives as SIGBREAK
    (cli._stop_signal). It travels through the console the two processes share, so it can
    be sent only when this server has one and fsoctl was started on it (see _exec).
    """
    if not _WINDOWS:
        proc.terminate()
        return True
    if not shares_console:
        return False
    try:
        proc.send_signal(_CTRL_BREAK_EVENT)
    except OSError:
        return False
    return True


def _left_within(proc: subprocess.Popen, seconds: float) -> bool:
    """Wait up to `seconds` for the process to end; True if it did."""
    try:
        proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        return False
    return True


def _exec(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run one fsoctl command; on timeout ask it to stop, then end it (replaced in tests).

    Receives the full command and the limit in seconds. Returns the finished process, or raises
    subprocess.TimeoutExpired after the process has been stopped either way.
    WHY not subprocess.run(timeout=...): that sends SIGKILL at once, which skips fsoctl's
    cleanup and leaves a launched engine holding a session slot until its runtime limit.

    On Windows, how fsoctl is started decides whether it can be asked (measured in
    the VM, 2026-11-16, seven cases for three kinds of parent; results note, "Stopping a
    timed-out fsoctl"):
    - this server has a console (Claude Code in a terminal; also a console without a
      window): fsoctl starts on that console in a process group of its own, and Ctrl-Break
      to the group reaches it. No window opens: the console already exists.
    - this server has no console: a console program started from it would open a console
      WINDOW on the user's desktop, so fsoctl starts with CREATE_NO_WINDOW. It then has a
      console of its own that Ctrl-Break from here cannot reach, and a timeout ends it at
      once. Sessions it had started stay until their own limits; `cleanup` and `list` show
      them (the timeout's hint says so).
    """
    extra = {}
    shares_console = False
    if _WINDOWS:
        shares_console = _has_console()
        extra["creationflags"] = _CREATE_NEW_PROCESS_GROUP | (
            0 if shares_console else _CREATE_NO_WINDOW)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            cwd=REPO, env=os.environ.copy(), **extra)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if not (_ask_to_stop(proc, shares_console) and _left_within(proc, TERM_GRACE_SEC)):
            proc.kill()
            proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _ctl(*args: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    """Run `fsoctl --json <args>` and return its JSON output, or a JSON error."""
    cmd = [sys.executable, "-m", "fsoctl", "--json", *args]
    try:
        r = _exec(cmd, timeout)
    except subprocess.TimeoutExpired:
        how = ("fsoctl was asked to stop (Ctrl-Break) where this server has a console, and "
               "ended at once where it has none; " if _WINDOWS
               else "fsoctl was asked to stop (SIGTERM) and then killed if needed; ")
        return json.dumps({"ok": False, "message": f"fsoctl timed out after {timeout:.0f}s",
                           "hint": how + "a session it started may still be running: check "
                                         "`list`"})
    out = r.stdout.strip()
    if out.startswith("{"):
        return out
    return json.dumps({"ok": r.returncode == 0, "message": (r.stderr or out).strip()[-2000:],
                       "exit_code": r.returncode})


def _opt(name: str, value) -> list[str]:
    """Render an optional flag: [] when unset, ["--name"] for True, ["--name=value"] otherwise."""
    if value is None or value is False:
        return []
    if value is True:
        return [f"--{name}"]
    return [f"--{name}={value}"]


def _pos(*values) -> list[str]:
    """Positional values, after `--` so none of them can be read as an option (see module doc)."""
    return ["--", *(str(v) for v in values)]


# ---- prompts: the agent guide's recipes as /fso-harness:<name> commands ----------------------
# One source: each prompt returns the matching "## <heading>" section of docs/AGENT-GUIDE.md, so
# the guide and the commands cannot drift apart (tests/mcp_check.py checks every heading exists).

GUIDE = REPO / "docs" / "AGENT-GUIDE.md"
PROMPTS = {
    "playtest_mission": "Playtest a mission with scripts",
    "watch_mission": "Watch a mission as it happens, and repeat a run",
    "test_engine_change": "Test an engine code change",
    "check_mod": "Write and check a mission or a table in a scratch mod",
    "compare_builds": "Compare a branch with master",
    "read_crash": "Read a crash",
    "reproduce_multiplayer_bug": "Reproduce a multiplayer bug",
    "fly_mission": "Fly a mission",
}


def _guide_section(heading: str) -> str:
    """Return the guide's `## heading` section (heading line included) up to the next heading."""
    text = GUIDE.read_text(encoding="utf-8")
    start = text.index(f"\n## {heading}\n") + 1
    end = text.find("\n## ", start + 1)
    body = text[start:] if end == -1 else text[start:end]
    return (body.strip()
            + "\n\nTools are listed by the fso-harness MCP server; every call returns JSON.")


def _register_prompt(name: str, heading: str) -> None:
    """Register one guide recipe as an MCP prompt named `name`."""
    def recipe() -> str:
        return _guide_section(heading)
    recipe.__name__ = name
    recipe.__doc__ = f"fso-harness recipe: {heading.lower()}."
    mcp.prompt(name=name, description=recipe.__doc__)(recipe)


for _name, _heading in PROMPTS.items():
    _register_prompt(_name, _heading)


# ---- sessions --------------------------------------------------------------------------------

# Seconds a launch can spend BEFORE its readiness wait starts, plus a stop on failure: the
# launch.lock wait (60 s), the bridge.lock wait (60 s), the scope start (10 s), a stop (~55 s:
# runner wait 25 s + scope stop 20 s + kill wait 10 s), and for --sound the sink's creation and
# checks (sound.LAUNCH_WORST_SEC, 70 s) and its unload (sound.REMOVE_WORST_SEC, 30 s), and the
# update check before the launch (update.TOTAL_WAIT_SEC, 4 s, at most once a day).
# Keep in step with launcher._LOCK_WAIT and bridge_install._LOCK_WAIT (tests/mcp_check.py
# checks the sum). With a smaller margin a slow but healthy launch was cancelled by SIGTERM.
LAUNCH_EXTRA_SEC = 60 + 60 + 10 + 55 + 40 + 30 + 70 + 4


@mcp.tool()
def launch(mods: str = "", mission: str | None = None, vulkan: bool = False,
           res: str = "1280x720", skip_movies: bool = False, pilot: str = "chooser",
           pilot_source: str | None = None, dismiss_popups: bool = False,
           skip_command_briefing: bool = False, skip_briefing: bool = False,
           allow_eval: bool = False, qtfred: bool = False, binary: str | None = None,
           interactive: bool = False, runtime: int = 1800, ready_timeout: float = 240.0,
           extra_args: list[str] | None = None, match: str | None = None,
           role: str | None = None, port: int | None = None, connect: str | None = None,
           game_name: str | None = None, closed: bool = False,
           wait_for_players: int | None = None,
           network: str | None = None, sound: bool = False, visible: bool = False,
           display: str | None = None, seed: int | None = None,
           campaign: str | None = None, renderdoc: bool = False) -> str:
    """Start a game (or qtFRED) session on a private virtual display; returns its id once ready.
    On Windows the session runs on a hidden desktop of its own; visible=true (Windows only)
    puts the game window on the user's desktop instead.

    Multiplayer: match_create first, then launch role="standalone" | "host" | "client" with
    match=<id>; each session gets the next free port, clients auto-join `connect` (default the
    match's server); mission on a host/client starts that mission with no human;
    wait_for_players=N beside it starts only once N players are in (without it the mission starts
    at once and clients that come later do not get in). Sessions use
    the machine's real network by default, as the stock game does (each gets its own UDP game
    port); network="private" puts the engine in its own loopback-only network instead;
    network="sandbox" adds a bwrap sandbox around the engine for untrusted builds (no home, game
    data read-only, OpenGL only, sound refused; a mod folder that is a link out of FS2PATH is
    refused unless the user listed where it leads, and so is one the engine could not see). A match
    session always takes its match's network (chosen at match_create).

    pilot: "chooser" | "existing:NAME" (needs pilot_source: a folder holding that pilot's files)
    | "create:NAME". mods: comma-separated mod folders in FS2PATH; a package subfolder with /
    (e.g. "trollferno-1.0.0/trollferno"). Startup stages can each be skipped: skip_movies,
    dismiss_popups, skip_command_briefing (with any fiction viewer before it), skip_briefing
    (with mission = straight into gameplay). campaign (e.g. "FreeSpace2.fc2", instead of
    mission; needs pilot create:NAME, or existing:NAME + pilot_source to continue an earlier
    session's campaign): starts the campaign's current mission from the main hall; each handoff
    leaves an event of kind "campaign" (events kinds=["campaign"]; its screen is briefing,
    debriefing, red_alert or loop_brief); status's pilot_source continues it later; guide
    campaign. allow_eval enables lua/post_event. interactive
    drops -noninteractive (an engine Error() then waits on a dialog instead of ending the
    session). runtime is the hard limit in seconds after which the session is killed (default
    30 min). sound=true plays the
    game's audio into its own null sink (never the speakers; the result's sound.sink names it,
    record <sink>.monitor); default -nosound. display (Linux): "weston" draws on the GPU,
    "xvfb" in software (identical pixels for compare); default picks weston when it can run and
    says why in warnings when it cannot. seed: the AI's random seed (1..2147483647), for a
    single-player game (a match or qtFRED never gets one). Omitted, a random one is chosen and
    reported, so the run can be repeated; 0 runs unseeded. Two kinds of build differ: one that
    was scanned and has no -seed flag runs unseeded whatever is asked (seed null; warnings say
    so when you gave one), and one that could not be scanned (a packed AppImage) gets a seed
    only when you give one. The result's repeatability says how far a rerun will match. For
    qtFRED, open missions with fred_open (it works on a copy); launch refuses a qtFRED mission
    outside the harness's copy folder.
    renderdoc=true (with vulkan) attaches RenderDoc for capture_frame and explain_pixel; slower.
    """
    args = ["launch", *_opt("mods", mods or None), *_opt("mission", mission),
            *_opt("vulkan", vulkan), f"--res={res}", *_opt("skip-movies", skip_movies),
            f"--pilot={pilot}", *_opt("pilot-source", pilot_source),
            *_opt("dismiss-popups", dismiss_popups),
            *_opt("skip-command-briefing", skip_command_briefing),
            *_opt("skip-briefing", skip_briefing), *_opt("allow-eval", allow_eval),
            *_opt("qtfred", qtfred), *_opt("binary", binary), *_opt("interactive", interactive),
            f"--runtime={runtime}", f"--ready-timeout={ready_timeout}",
            *_opt("match", match), *_opt("role", role), *_opt("port", port),
            *_opt("connect", connect), *_opt("game-name", game_name), *_opt("closed", closed),
            *_opt("wait-for-players", wait_for_players),
            *_opt("network", network), *_opt("sound", sound), *_opt("visible", visible),
            *_opt("display", display), *_opt("seed", seed), *_opt("campaign", campaign),
            *_opt("renderdoc", renderdoc)]
    if extra_args:
        args += ["--", *extra_args]
    return _ctl(*args, timeout=ready_timeout + LAUNCH_EXTRA_SEC)


@mcp.tool()
def status(id: str) -> str:
    """Session record, whether it is alive, and the bridge heartbeat with its age (stale > 5 s)."""
    return _ctl("status", *_pos(id))


@mcp.tool()
def stop(id: str) -> str:
    """Stop a session (kills it; idempotent). The run folder is kept for crash_report."""
    return _ctl("stop", *_pos(id), timeout=120)


@mcp.tool(name="list")
def list_sessions() -> str:
    """List all sessions."""
    return _ctl("list")


@mcp.tool()
def guide(section: str | None = None) -> str:
    """Read the agent guide: omit `section` to list its sections, or name one (a unique part of
    the heading is enough, e.g. "fly" for "Fly a mission"). The recipes and engine facts that do
    not fit in the server instructions live here; read the matching section before a task."""
    return _ctl("guide", *(_pos(section) if section else []), timeout=30)


@mcp.tool()
def version() -> str:
    """The harness version this server runs (compare with bridge_info's version from status).
    When a newer release is known, `latest` and `update` are in the reply (GitHub is asked at
    most about once a day). Report that to the user; no tool updates the harness."""
    return _ctl("version", timeout=30)


@mcp.tool()
def doctor(workflow: str | None = None) -> str:
    """What a workflow needs on this machine and what is missing, before you run it: programs, the
    game folder, the builds. The harness's variables are those stored when this server was
    registered (mcp/register.sh or .ps1 again changes them); PATH is Claude Code's own. ready: can
    it run, as far as this can tell (see confirm); missing: why, the fix, and the workflows it stops
    or only limits. workflow: launch, compare, validate, fred, replay or build; none: all."""
    return _ctl("doctor", *_opt("for", workflow), timeout=30)


@mcp.tool()
def cleanup(older_than: float = 600) -> str:
    """Delete run folders of finished sessions older than `older_than` seconds (default 10 min).

    Sessions still starting, running or shutting down are never touched. Every launch already
    does this for runs older than a day (crashed ones: a week).
    """
    return _ctl("cleanup", f"--older-than={older_than}")


@mcp.tool()
def match_create(label: str = "", network: str = "real") -> str:
    """Create a match for one multiplayer game; returns its id. Launch the server and clients
    into it with launch(match=..., role=...). network="real" (default): the machine's network,
    as the stock game, each session on its own UDP port; network="private": a loopback-only
    network nothing on the LAN or the internet can reach. Remove it with match_remove when done."""
    return _ctl("match", "create", *_opt("label", label or None), f"--network={network}")


@mcp.tool()
def match_list() -> str:
    """List multiplayer matches, their networks and the sessions in each."""
    return _ctl("match", "list")


@mcp.tool()
def match_remove(id: str) -> str:
    """Stop every session in a match, then end it (and its network, for a private match)."""
    # Up to three sessions, each stop up to TERM_GRACE_SEC, then the holder (QA XFA-3): the
    # default budget would interrupt the removal halfway and leave members alive.
    return _ctl("match", "remove", id, timeout=3 * TERM_GRACE_SEC + 30)


# ---- observing -------------------------------------------------------------------------------

@mcp.tool()
def screenshot(id: str, crop: str | None = None, scale: float | None = None,
               full: bool = False) -> list:
    """Screenshot the session window; returns the image and its path/size. crop: WxH+X+Y.

    full=True shows the whole display, including qtFRED dialogs and open menus, and returns
    window_origin. With full=True, crop is in display coordinates. To click a point in the image:
    divide by scale (if given), add the crop's X/Y (if given), subtract window_origin.
    """
    text = _ctl("screenshot", *_opt("crop", crop), *_opt("scale", scale), *_opt("full", full),
                *_pos(id))
    result: list = [text]
    try:
        path = Path(json.loads(text)["path"])
        if path.stat().st_size <= INLINE_IMAGE_MAX_BYTES and path.read_bytes()[:8] == PNG_SIGNATURE:
            result.insert(0, Image(path=str(path)))
    except (KeyError, ValueError, OSError):
        pass   # the JSON text (with the error) is still returned
    return result


@mcp.tool()
def log(id: str, source: str = "auto", tail: int = 200, grep: str | None = None) -> str:
    """Tail the session log (source auto|engine|fso) and list warnings/errors/asserts
    (problems_note, without a debug log: a release build leaves out most warnings and every
    assert)."""
    return _ctl("log", f"--source={source}", f"--tail={tail}", *_opt("grep", grep), *_pos(id))


@mcp.tool()
def state(id: str, ships: bool = True, goals: bool = True, events: bool = True,
          limit: int = 200, offset: int = 0) -> str:
    """Game state, mission time, player, ships (pos, hull, shields, target), goals, events.
    Each list holds `limit` entries (at most 1000) after the first `offset`; ships_total,
    goals_total, events_total and the *_truncated flags say when more follow."""
    return _ctl("state", *_opt("no-ships", not ships), *_opt("no-goals", not goals),
                *_opt("no-events", not events), f"--limit={limit}", f"--offset={offset}",
                *_pos(id), timeout=60)


@mcp.tool()
def journal(id: str) -> str:
    """Actions recorded for a session (for replay), each with its outcome."""
    return _ctl("journal", *_pos(id))


@mcp.tool()
def crash_report(id: str) -> str:
    """How a session's engine ended: signal, core dump, gdb backtrace, log problems, popups."""
    return _ctl("crash_report", *_pos(id), timeout=300)


# ---- acting ----------------------------------------------------------------------------------

@mcp.tool()
def sexp(id: str, expr: str, mode: str = "eval") -> str:
    """Evaluate a sexp in the running mission: eval (bool), number, or run (inside a when).
    Strings use ! as quotes, e.g. ( is-destroyed-delay 0 !Alpha 2! ). Max 7999 bytes."""
    return _ctl("sexp", f"--mode={mode}", *_pos(id, expr))


@mcp.tool()
def lua(id: str, code: str, require_checked: bool = False) -> str:
    """Run free-form Lua in the engine (session launched with allow_eval; audited). Flying the
    player from Lua: read guide("fly") first; a tested pilot is in examples/pilot/.
    require_checked: refuse code the pre-check could not fully read (see reply lua_check)."""
    return _ctl("lua", *_opt("require-checked", require_checked), *_pos(id, code))


@mcp.tool()
def post_event(id: str, name: str) -> str:
    """Post a raw game event such as GS_EVENT_QUIT_GAME (allow_eval sessions; audited)."""
    return _ctl("post_event", *_pos(id, name))


@mcp.tool()
def answer_popup(id: str, choice: int = 0) -> str:
    """Answer the popup that is open now with button `choice` (0 = first button)."""
    return _ctl("answer_popup", f"--choice={choice}", *_pos(id))


@mcp.tool()
def pilot(id: str, pitch: float = 0.0, heading: float = 0.0, bank: float = 0.0,
          forward: float = 0.0, primary: bool = False, secondary: bool = False, cm: bool = False,
          seconds: float = 1.0, stop_on_collision: bool = True) -> str:
    """Fly the player ship for `seconds` of mission time (axes -1..1; fire flags fire every
    frame), then hand control back. Refused while paused. The reply says whether the flight
    completed and why it stopped. A NEW contact stops the flight (stopped_because "collision");
    `collision.direction` gives where it is in the ship's axes (right/up/forward, unit length):
    steer the other way, reversing if it is ahead, and fly off. Contact that began before the
    flight does not stop it, so the escape flight works; `touching` says whether you are still
    in contact. stop_on_collision=false keeps flying (`collisions` still counts contacts).
    For aiming and dogfighting (a new stick value every frame), use a Lua controller instead:
    guide("fly")."""
    return _ctl("pilot", f"--pitch={pitch}", f"--heading={heading}", f"--bank={bank}",
                f"--forward={forward}", *_opt("primary", primary), *_opt("secondary", secondary),
                *_opt("cm", cm), f"--seconds={seconds}",
                *([] if stop_on_collision else ["--no-stop-on-collision"]), *_pos(id),
                timeout=seconds * 10 + 60)


@mcp.tool()
def telemetry(id: str, action: str, seconds: float | None = None, hz: float | None = None,
              around: str | int | None = None) -> str:
    """Per-frame flight telemetry, OFF unless switched on: action on | off | read | clear.
    Turn it on only for runs that need flight-quality data (it costs work every frame). read
    returns a summary (aim error, % of frames within 3 degrees of the target, wiggle = turn-rate
    sign flips per second, collisions) plus samples at `hz` (2, max 10) over the last `seconds`
    (10, max 120), as compact arrays under one column list (aim/distance -1 = no target). Every
    reply has `error` (an error switches it off) and `last_row_t` vs `now` (rows stopped).
    around: a kind (collision, death, player_lethal_hit...: the newest) or a record's `i` from
    events; read then returns EVERY recorded frame within `seconds` (0.5, max 5) of it, at most 400
    (rows_left_out counts the rest); no hz. Right after the event only the frames before it exist:
    advance a second first."""
    return _ctl("telemetry", *_opt("seconds", seconds), *_opt("hz", hz), *_opt("around", around),
                *_pos(id, action))


@mcp.tool()
def autopilot(id: str, on: bool) -> str:
    """Let the AI fly the player ship (on) or take control back (off)."""
    return _ctl("autopilot", *_pos(id, "on" if on else "off"))


@mcp.tool()
def time(id: str, compression: float | None = None, pause: bool = False,
         resume: bool = False) -> str:
    """Time compression in percent (100 = normal, 400 = 4x), or pause / resume. The reply reads
    back the values actually in effect."""
    return _ctl("time", *_opt("compression", compression), *_opt("pause", pause),
                *_opt("resume", resume), *_pos(id))


@mcp.tool()
def keys(id: str, keys: list[str], hold_ms: int = 0) -> str:
    """Press keys on the session window (xdotool names: Return, alt+r, KP_4). hold_ms 0..10000."""
    return _ctl("keys", f"--hold-ms={hold_ms}", *_pos(id, *keys))


@mcp.tool()
def click(id: str, x: int, y: int, button: int = 1, double: bool = False) -> str:
    """Click at window coordinates."""
    return _ctl("click", f"--button={button}", *_opt("double", double), *_pos(id, x, y))


@mcp.tool()
def move(id: str, x: int, y: int) -> str:
    """Move the pointer to window coordinates without clicking (hover). Returns where the
    pointer really is, in display coordinates."""
    return _ctl("move", *_pos(id, x, y))


@mcp.tool()
def drag(id: str, x1: int, y1: int, x2: int, y2: int, button: int = 1) -> str:
    """Press at (x1,y1), move to (x2,y2), release (window coordinates)."""
    return _ctl("drag", f"--button={button}", *_pos(id, x1, y1, x2, y2))


@mcp.tool()
def scroll(id: str, x: int, y: int, clicks: int) -> str:
    """Turn the mouse wheel at a point: positive = up, negative = down (at most 50 clicks)."""
    return _ctl("scroll", *_pos(id, x, y, clicks))


@mcp.tool()
def wait_for(id: str, kind: str, value: str, timeout: float = 60.0) -> str:
    """Block until a condition holds: kind = state | mission_time | event_true | event_false |
    goal ("Name=complete") | destroyed | departed | log (regex on new log lines) | collision
    (any value; the next contact the player starts, with its direction) | damage ("any" or
    target=SHIP,attacker=SHIP,lethal=1|0; the next matching hit). Event and ship names must exist
    in the mission and may not contain " ! ( or )."""
    return _ctl("wait_for", f"--timeout={timeout}", *_pos(id, kind, value), timeout=timeout + 30)


@mcp.tool()
def replay(source_id: str, speed: float = 1.0, binary: str | None = None,
           renderer: str | None = None, align: str = "time", require_seed: bool = False,
           no_sound: bool = False, checks_file: str | None = None) -> str:
    """Launch a new session like source_id (same seed) and re-issue the actions that succeeded
    there (same commands, not guaranteed same results). Failed actions are listed under
    `skipped`; `warnings` are the new launch's. align: time (each gameplay action waits for its
    recorded mission time), frame (its gameplay frame), wall (recorded wall-clock offsets only).
    Then diverge(source_id, new) shows where the runs parted. Runs in the sandbox only when the
    recorded session did. require_seed: refuse an unseeded recording or a build without -seed;
    a multiplayer recording is refused. A --sound recording replays with sound; no_sound=true
    replays it silent. released_late: held actions that ran late or not at all; null when that
    could not be read, and released_late_unread when the list may be short. checks_file
    (absolute path): `checks` has its verdict on the new run so far; final=false: it can still
    change, ask the checks tool later."""
    return _ctl("replay", f"--speed={speed}", *_opt("binary", binary),
                *_opt("renderer", renderer), f"--align={align}",
                *_opt("require-seed", require_seed), *_opt("no-sound", no_sound),
                *_opt("checks", checks_file),
                *_pos(source_id), timeout=3600)


# ---- observing a running game -----------------------------------------------------------------

@mcp.tool()
def advance(id: str, seconds: float | None = None, until_kind: str | None = None,
            until_value: str | None = None, interrupts: list[str] | None = None,
            pause_after: bool = True, timeout: float | None = None) -> str:
    """Run the mission for `seconds` of mission time (or until a wait_for condition until_kind/
    until_value holds), then PAUSE it, so thinking time never moves the game. interrupts stop it
    early: player_hit, player_hull_below:N, message, death, death:SHIP, arrive, depart, goal,
    event, collision. Reply: stopped_because, ran_seconds, player hull/shields, event_counts,
    events (first 30; events_truncated when there are more, events_dropped when the log had
    already pushed some out), not_recorded and bridge_faults as in `events`, and cursor (events
    from it goes on after the ones shown). Works from paused. Not in multiplayer."""
    # collision and damage need no value ("any"); for the other kinds a missing value is left out,
    # so fsoctl refuses it with its own message instead of being sent the text "None" (QA CR-17)
    if until_value is None and until_kind in ("collision", "damage"):
        until_value = "any"
    until = ([f"--until-kind={until_kind}", *_opt("until-value", until_value)] if until_kind
             else [])
    ints = [f"--interrupt={i}" for i in interrupts or []]
    budget = timeout if timeout is not None else (seconds * 10 + 30 if seconds else 600)
    return _ctl("advance", *_opt("seconds", seconds), *until, *ints,
                *_opt("no-pause", not pause_after), *_opt("timeout", timeout), *_pos(id),
                timeout=budget + 30)


@mcp.tool()
def bridge_info(id: str) -> str:
    """The loaded bridge: its version and, per engine hook, installed, "not in this build" (the
    engine's own list), "not found in this build's file" (a scan, which can miss a name; the
    launch reply says what settles it), "not listed" (a file that could not be scanned), or why
    it failed. Read it when deaths, arrivals, messages or damage never show up in events."""
    return _ctl("bridge_info", *_pos(id), timeout=30)


@mcp.tool()
def sitrep(id: str, radius: float = 5000.0, limit: int = 8, protect: str | None = None) -> str:
    """The player's situation in one small reply: hull, shields, energy, afterburner, ammo,
    target; hostiles within radius (nearest first, targeting_me); missiles homing on the player
    with eta; goals; the last few events (deaths, messages, hits, goals; not_recorded and
    bridge_faults as in `events`). protect: a ship to escort; `protect` then has its hull, the
    weapons homing on it (fired_by, eta) and the ships but yours targeting it, of any team and at
    any range (turrets = their working guns on it), nearest to it first; your_range and direction
    are from the player."""
    return _ctl("sitrep", f"--radius={radius}", f"--limit={limit}", *_opt("protect", protect),
                *_pos(id), timeout=60)


@mcp.tool()
def events(id: str, since: int = 0, limit: int = 200, kinds: list[str] | None = None) -> str:
    """What happened since cursor `since` (pass the last reply's next): death (killer, weapon),
    arrive, depart, subsystem, message, hud, damage (summed per second), player_lethal_hit,
    goal, event, collision, state, mission (with what the run could record: hooks, mp),
    mission_end, final_look (the last look at goals and events was taken), closing_look (a stop
    or quit the engine closes no mission for, e.g. from the pause screen, looked once more),
    events_unwatched (once a run each: events whose names cannot be read, and events that
    share a name), bridge_fault (the harness's own code failed); each with frame f and mission
    time t. not_recorded {kind: why}: kinds this session could not write, or not all of; one
    missing does not mean it did not happen. bridge_faults {where: error}: the harness failed in
    this session, so any record may be missing (its records say when each place first failed).
    Single events that cannot be watched are in events_unwatched, written once as a run starts
    (ask with since=0)."""
    k = [f"--kinds={','.join(kinds)}"] if kinds else []
    return _ctl("events", f"--since={since}", f"--limit={limit}", *k, *_pos(id), timeout=60)


@mcp.tool()
def checks(id: str, file: str) -> str:
    """Evaluate a check file (absolute path; JSON list of {name, expect|forbid, after?, within?,
    unless_seen?}; guide checks) over this run's events: verdict passed, failed or inconclusive
    (cannot be decided yet, what should set it off never happened, or the session could not
    have recorded what was not seen), first_unmet, the run judged, final (cannot change any
    more), each check's verdict and why. Live or stopped."""
    return _ctl("checks", *_pos(id, file), timeout=120)


@mcp.tool()
def damage(id: str, target: str | None = None, limit: int = 50) -> str:
    """Damage ledger for this run of the mission: target, attacker, weapon, hull and shield
    damage, hits, lethal hits; largest first. available=false: nothing feeds it for this run
    (why: no hook in this build, or a multiplayer client; a player host's session has it).
    bridge_faults: the harness failed in this run, so hits may be missing."""
    return _ctl("damage", *_opt("target", target), f"--limit={limit}", *_pos(id), timeout=60)


@mcp.tool()
def summary(id: str) -> str:
    """The run's outcome: termination (running, player_died, mission_end, not_in_mission;
    termination_note when the death or the end could not show),
    goals, simulated seconds, seed, gameplay frames, events logged, trace checkpoints taken
    (running: up to a real second more than the trace files hold; trace_status and diverge
    write them first)."""
    return _ctl("summary", *_pos(id), timeout=60)


@mcp.tool()
def trace_status(id: str) -> str:
    """How many per-second state checkpoints the bridge has taken, and how many are on disk
    (on_disk: what diverge reads)."""
    return _ctl("trace_status", *_pos(id), timeout=60)


@mcp.tool()
def diverge(a: str, b: str) -> str:
    """Compare two sessions' per-second state traces (running or stopped): the first mission
    second at which they differ and which ships differ. same_until: the last second of an
    unbroken matching stretch; first_unpaired: the second only one run recorded that ended it
    with compared seconds still to come, else the earliest such second (often the longer run's
    tail). Same seed needed to expect a match."""
    return _ctl("diverge", *_pos(a, b), timeout=120)


# ---- making and checking ---------------------------------------------------------------------

@mcp.tool()
def build(worktree: str, build_dir: str = "build", targets: list[str] | None = None,
          jobs: int = 14, timeout: float = 3600, config: str | None = None) -> str:
    """Build a configured FSO worktree in a capped scope; returns parsed compiler errors (errors
    first), and the log tail when it fails. A failed build is ok:false with code 9.
    config: the configuration to build where one build folder holds several (Visual Studio:
    Debug, Release, FastDebug); leave it out for Ninja and Makefile folders.
    Runs the source tree's own build scripts as the user, outside any sandbox."""
    tgt = [f"--target={t}" for t in targets or []]
    return _ctl("build", f"--build-dir={build_dir}", *tgt, f"--jobs={jobs}",
                f"--timeout={timeout}", *_opt("config", config), *_pos(worktree),
                timeout=timeout + 60)


@mcp.tool()
def scratch_mod(action: str, name: str | None = None, label: str | None = None) -> str:
    """create / list / remove throwaway mod folders (fso_harness_scratch_*) in FS2PATH."""
    return _ctl("scratch_mod", *_opt("label", label), *_pos(action, *([name] if name else [])))


@mcp.tool()
def validate(mods: str = "", mission: str | None = None, binary: str | None = None,
             timeout: float = 240) -> str:
    """Load mods (and a mission) and report warnings, errors, problems and popups. aborted:true
    comes with abort_reason (engine_died or timeout). launch_warnings are the harness's own about
    the launch. Missing mod folders are refused. Runs the build outside the sandbox."""
    # Two bounded waits of `timeout` each (launch readiness, then the target state), plus stop.
    return _ctl("validate", *_opt("mods", mods or None), *_opt("mission", mission),
                *_opt("binary", binary), f"--timeout={timeout}", timeout=2 * timeout + 180)


@mcp.tool()
def vp(action: str, archive: str, pattern: str = "*", dest: str | None = None,
       overwrite: bool = False) -> str:
    """list or extract files in a .vp archive (glob pattern on paths inside it). extract refuses
    to overwrite existing files unless overwrite=true; the result lists what it overwrote."""
    return _ctl("vp", *_opt("overwrite", overwrite),
                *_pos(action, archive, pattern, *([dest] if dest else [])), timeout=600)


@mcp.tool()
def mission_inspect(mission: str, mods: str = "", section: str | None = None,
                    name: str | None = None) -> str:
    """Read a mission file without launching: counts, then wings, goals, events and ships (class,
    team, wing or arrival cue). Goals and events come without conditions, unless you give section
    (ships|wings|goals|events; long conditions cut) or name (a glob like "Alpha*"; uncut if they
    fit). A cue is the file's text; read what stands beside it: chained (the event waits for that
    one first), arrival_delay, arrival_from (nothing arrives unless that ship is there),
    docked_with (they arrive together, on their leader's cue; (false) is normal for the others),
    reinforcement (its cue only makes it ready to be called), destroyed_before_start (a wreck),
    starts_invalid (a goal switched off until the mission validates it).
    left_out counts rows there was no room for. Reads the text only: `validate` checks it."""
    return _ctl("mission_inspect", *_opt("mods", mods or None), *_opt("section", section),
                *_opt("name", name), *_pos(mission))


# ---- qtFRED ----------------------------------------------------------------------------------

@mcp.tool()
def fred_open(mission: str, mods: str = "", binary: str | None = None) -> str:
    """Open a COPY of a mission in qtFRED (found in data/missions or inside .vp archives, in the
    engine's mod order). Damaged archives are skipped and listed.
    Runs qtFRED outside the sandbox."""
    return _ctl("fred_open", *_opt("mods", mods or None), *_opt("binary", binary),
                *_pos(mission), timeout=330)


@mcp.tool()
def fred_save(id: str) -> str:
    """Save the mission copy (Ctrl+S); reports whether the error check opened instead."""
    return _ctl("fred_save", *_pos(id))


@mcp.tool()
def fred_camera(id: str) -> str:
    """Save, then return qtFRED's camera position, orientation and forward vector."""
    return _ctl("fred_camera", *_pos(id))


@mcp.tool()
def fred_check(id: str) -> str:
    """Run qtFRED's pre-save error check and read it by OCR (with a screenshot to verify)."""
    return _ctl("fred_check", *_pos(id), timeout=120)


@mcp.tool()
def fred_select(id: str, x1: int, y1: int, x2: int, y2: int) -> str:
    """Marquee-select a window rectangle in qtFRED; returns the selection status line (OCR),
    whether it changed, and how many drags it took (one retry when nothing changed)."""
    return _ctl("fred_select", *_pos(id, x1, y1, x2, y2))


@mcp.tool()
def fred_selection(id: str) -> str:
    """Read qtFRED's selection status line (OCR from a fixed crop)."""
    return _ctl("fred_selection", *_pos(id))


# ---- analysis --------------------------------------------------------------------------------

@mcp.tool()
def api_docs(binary: str | None = None, mods: str = "", refresh: bool = False) -> str:
    """Paths to this build's own sexp reference (sexps.html) and Lua API (scripting.lua/json).
    Runs the build outside the sandbox: never for one that is launched with network="sandbox"."""
    # Launch readiness (240 s) + file wait (120 s) + clean quit + margin.
    return _ctl("api_docs", *_opt("binary", binary), *_opt("mods", mods or None),
                *_opt("refresh", refresh), timeout=720)


@mcp.tool()
def model_info(mods: str = "", filter: str | None = None, binary: str | None = None) -> str:
    """Face counts per model and LOD from the engine's -pofspew; complete=false if it crashed.
    Runs the build outside the sandbox."""
    return _ctl("model_info", *_opt("mods", mods or None), *_opt("filter", filter),
                *_opt("binary", binary), timeout=1020)


@mcp.tool()
def capture_frame(id: str) -> str:
    """Record one frame of a session launched with vulkan and renderdoc: every draw, texture,
    shader and call stack. Returns the .rdc path for explain_pixel. Pause first to choose the
    moment. The last 10 captures are kept."""
    return _ctl("capture_frame", *_pos(id), timeout=120)


@mcp.tool()
def explain_pixel(capture: str, at: list[int] | None = None, full: bool = False) -> str:
    """Why do these pixels look like this? For each: the draw that gave it its colour (FSO's own
    labels), shader, textures, FSO function and line, what lies under it, and which draws were
    turned away and why. at: [x1, y1, x2, y2, ...] from the top left. Without `at` it only saves
    the frame as a PNG (`picture`): read that to choose pixels. full adds the trace as data."""
    return _ctl("explain_pixel", *_opt("full", full), *_pos(capture, *map(str, at or [])),
                timeout=240)


@mcp.tool()
def frame_stats(mission: str, mods: str = "", seconds: float = 30.0,
                binary: str | None = None, vulkan: bool = False) -> str:
    """Frame-time percentiles (engine profiler) for `seconds` of mission time; the whole run is
    under whole_run. The window cut is approximate (see window_method). Read `warnings`: one says
    when no GPU display could be had and the frames were drawn in software. Runs the build
    outside the sandbox."""
    # Launch + reach gameplay (2 x 240 s) + the window (seconds*10 + 60) + clean quit + margin.
    return _ctl("frame_stats", *_opt("mods", mods or None), f"--seconds={seconds}",
                *_opt("binary", binary), *_opt("vulkan", vulkan), *_pos(mission),
                timeout=seconds * 10 + 720)


@mcp.tool()
def compare(a: str, b: str, steps_file: str, launch: str = "{}", pos_tol: float = 1.0,
            hull_tol: float = 1.0, image_tol: float = 0.01, require_seed: bool = False,
            checks_file: str | None = None) -> str:
    """Run a scenario (JSON steps file) on builds a and b; diff state and screenshots. For a build
    you do not trust put "network": "sandbox" in launch; without it both run outside the sandbox.
    identical_within_tolerance needs matching snapshots, goals/events and image difference.
    `warnings`: what each launch warned about, "a: " or "b: " in front. require_seed: refuse a
    build that cannot take the shared seed, before any launch. checks_file (absolute path;
    guide checks): `checks` has its verdict on each run, a and b; it does not change the
    comparison's own."""
    return _ctl("compare", f"--a={a}", f"--b={b}", f"--steps={steps_file}", f"--launch={launch}",
                f"--pos-tol={pos_tol}", f"--hull-tol={hull_tol}", f"--image-tol={image_tol}",
                *_opt("require-seed", require_seed), *_opt("checks", checks_file), timeout=7200)


@mcp.tool()
def renderer_compare(steps_file: str, launch: str = "{}", binary: str | None = None,
                     require_seed: bool = False) -> str:
    """Run a scenario on OpenGL then Vulkan; diff state and screenshots. Read `warnings`. Runs the
    build outside the sandbox (which has no GPU for the Vulkan half). require_seed: refuse a
    build that cannot take the shared seed."""
    return _ctl("renderer_compare", f"--steps={steps_file}", f"--launch={launch}",
                *_opt("binary", binary), *_opt("require-seed", require_seed), timeout=7200)


if __name__ == "__main__":
    mcp.run()
