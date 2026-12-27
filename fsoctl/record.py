"""Command journal for record/replay.

Every action sent to a session (bridge commands that change something, keys, clicks, drags,
scrolls) is appended to <run>/journal.jsonl with its time since launch and the game state it was
issued in. `replay` launches a new session with the same settings and re-issues the actions in
order, waiting for the same game state before each one.

Each entry also carries `at` when it is known: the gameplay frame, mission time, state and run
epoch at which the bridge took the command (its reply says so), or, for keyboard and mouse
actions, the same read from the bridge heartbeat (marked approx: the heartbeat is written every
30 frames or so). Replay with align "time" (the default) or "frame" asks the bridge to hold each
such command until that mission time or frame, so a replay that runs ahead of the recording
waits instead of acting early.

Honest limit (spec section 7): replay repeats the commands, not the results. The engine has no
fixed timestep (frame times come from the wall clock) and, without the session's seed, seeds
randomness from the clock, so two runs drift apart; `diverge` shows where.
"""
import argparse
import json
import math
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

from . import paths, platform, session, shadowdir
from .cli import register
from .errors import (
    EXIT_BRIDGE,
    EXIT_ENGINE,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    HarnessError,
)
from .platform import safefs

JOURNAL = "journal.jsonl"
MAX_ENTRIES = 100_000          # bounds load() and replay(); a longer journal is refused
# Bridge commands that only read; replaying them changes nothing, so they are not journaled.
READ_ONLY = frozenset({"ping", "basic_state", "bridge_info", "state", "check", "control_mode",
                       "sync", "events", "damage", "sitrep", "summary", "trace_status", "wait"})
# Not journaled at all: the reads above, plus pilot_cancel (ruling R6): it is cleanup for one
# timed-out flight, identified by that flight's seq, so replaying it could only cancel nothing.
# wait_cancel and advance_cancel are the same kind of cleanup.
UNJOURNALED = READ_ONLY | {"pilot_cancel", "wait_cancel", "advance_cancel", "closing_look"}
# How replay lines a command up with the recording: "time" holds it until the recorded mission
# time, "frame" until the recorded gameplay frame (exact only where frames are, -fixed_dt),
# "wall" only waits for the recorded wall-clock offset (the old behaviour).
ALIGNS = ("time", "frame", "wall")
_GAMEPLAY = "GS_STATE_GAME_PLAY"
# A timed-out command's fate (channel._timeout_error puts it in the error's details): "withdrawn"
# means it provably did not run; "taken_unknown" means the bridge took it and may have run it.
TIMEOUT_FATES = ("withdrawn", "taken_unknown")
# Exit code of a failed bridge command -> the journal's outcome word for it (QA SL-11).
OUTCOMES = {EXIT_REFUSED: "refused", EXIT_TIMEOUT: "timeout", EXIT_ENGINE: "engine_dead",
            EXIT_BRIDGE: "bridge_error"}
REPLAY_NOTE = ("same commands, not guaranteed same results: the engine has no fixed timestep and, "
               "without a seed, seeds randomness from the clock; `diverge` finds where two "
               "runs part")
_STATE_WAIT_SEC = 120.0


def _heartbeat(sess: session.Session) -> dict | None:
    """Return the bridge heartbeat file's contents, or None (qtFRED, not started, unreadable)."""
    try:
        data, _ = safefs.read(session.prefs_dir(sess), f"{paths.CHANNEL_REL}/ready.json")
        hb = json.loads(data)
    except (OSError, ValueError, RecursionError):   # RecursionError: deep nesting (CR2-1)
        return None
    return hb if isinstance(hb, dict) else None


def _current_state(sess: session.Session) -> str | None:
    """Return the game state from the bridge heartbeat file, or None (qtFRED, not started)."""
    hb = _heartbeat(sess)
    return hb.get("state") if hb else None


def _approx_at(sess: Any) -> dict | None:
    """Return an `at` stamp read from the heartbeat for an action the bridge never sees (keys,
    clicks), or None when the heartbeat has no gameplay count (an older bridge, qtFRED)."""
    hb = _heartbeat(sess)
    if not hb or not isinstance(hb.get("gameplay_frames"), int):
        return None
    at = {"frame": hb["gameplay_frames"], "t": hb.get("mission_time"),
          "state": hb.get("state"), "approx": True, "dialog": hb.get("popup") is not None}
    if isinstance(hb.get("run_epoch"), int):     # older bridges put no epoch in the heartbeat
        at["epoch"] = hb["run_epoch"]
    if isinstance(hb.get("run_frames"), int):    # frames since the run began (QA FR6-2)
        at["run_frame"] = hb["run_frames"]
    return at


def entry(sess: Any, kind: str, args: dict, seq: int | None = None) -> dict:
    """Return a journal entry stamped at issue time: time since launch, kind, args, game state.

    WHY stamped before the action but written after it (QA SL-11): replay waits for the state the
    action was ISSUED in, while only the reply says whether it ran. The channel builds the entry
    before sending and writes it with its outcome once the reply (or the failure) is known.
    """
    ent = {"t": round(time.time() - sess.created, 3), "kind": kind, "args": args,
           "state": _current_state(sess)}
    if seq is not None:
        ent["seq"] = seq          # the channel's issue order; breaks ties in t (Y-5)
    return ent


def outcome_of(err: HarnessError) -> str:
    """Return the journal outcome word for a failed bridge command (QA SL-11, ruling R6)."""
    fate = err.details.get("fate")
    if err.code == EXIT_TIMEOUT and fate in TIMEOUT_FATES:
        return fate
    return OUTCOMES.get(err.code, "error")


def write(sess: Any, ent: dict, outcome: str, at: dict | None = None) -> None:
    """Append an entry from entry() with its outcome (one of OUTCOMES' values, or "ok") and,
    when known, the `at` stamp of the moment it ran."""
    line = {**ent, "outcome": outcome}
    if at is not None:
        line["at"] = at
    with open(session.run_dir(sess) / JOURNAL, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def append(sess: Any, kind: str, args: dict) -> None:
    """Journal an action that has already succeeded (xinput's keys, clicks, drags, scrolls)."""
    write(sess, entry(sess, kind, args), "ok", at=_approx_at(sess))


def load(sid: str) -> list[dict]:
    """Return a session's journal entries in order (bounded by MAX_ENTRIES)."""
    path = session.run_dir(session.load(sid)) / JOURNAL
    if not path.exists():
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if len(out) >= MAX_ENTRIES:
                raise HarnessError(EXIT_USAGE, f"journal longer than {MAX_ENTRIES} entries",
                                   "replay a shorter session")
            out.append(json.loads(line))
    return out


_SPEED_MIN = 0.01        # 100 times slower than recorded at most
# What a replay's deadline allows beyond its journal's span: the launch's ready wait (240 s by
# default) and the last entries' own run time.
_REPLAY_SLACK_SEC = 600


def offsets(entries: list[dict], speed: float = 1.0) -> list[float]:
    """Return when to dispatch each entry, in seconds after the first: (t_i - t_0) / speed.

    WHY offsets and not gaps (cross-family review X-4): replay used to sleep the whole recorded
    gap after each command, but commands run synchronously, so their run time was counted twice
    and the replay drifted later with every step. Offsets are targets on one clock; replay sleeps
    only what remains until the next target, and not at all when it is already late.
    """
    # finite and not absurdly slow: nan passed the old check, and a replay's deadline grows
    # with 1/speed (H88-1)
    if not (math.isfinite(speed) and speed >= _SPEED_MIN):
        raise HarnessError(EXIT_USAGE, f"bad speed {speed}",
                           f"use a number from {_SPEED_MIN} up, 1 = real time")
    if not entries:
        return []
    t0 = entries[0]["t"]
    return [max(0.0, (e["t"] - t0) / speed) for e in entries]


def split_seed(extra: list[str]) -> tuple[list[str], int | None]:
    """Return (extra arguments without "-seed N", N or None).

    WHY: sessions recorded before --seed passed the seed as an extra argument, which launch now
    refuses (the record must name the seed it ran with); a replay of such a session moves it to
    the seed field instead. A "-seed" with no usable number after it is left for launch to judge.
    """
    for i, arg in enumerate(extra[:-1]):
        if arg.lower() == "-seed":
            try:
                n = abs(int(extra[i + 1]))
            except ValueError:
                return extra, None
            return extra[:i] + extra[i + 2:], n or None
    return extra, None


def _replay_pilot_source(sess: session.Session, players: Path) -> str:
    """The folder a replay copies an existing pilot from: the files the session was launched with
    (launcher.PILOT_AT_LAUNCH), else, for a record older than that copy, its prefs folder. The
    prefs folder holds the pilot as the run LEFT it: a campaign's save moves on as each mission
    starts, so a replay from it starts at a later mission (QA CR-2 / SL-2 / XFA-7 / TA-5)."""
    from .launcher import PILOT_AT_LAUNCH  # noqa: PLC0415 - launcher imports channel, which imports record
    at_launch = session.run_dir(sess) / PILOT_AT_LAUNCH
    return str(at_launch) if at_launch.is_dir() else str(players)


def _refuse_unreplayable(sess: session.Session) -> None:
    """Raise EXIT_REFUSED for a recording a replay cannot repeat: a multiplayer one (rebuilt it
    would be a single-player session, its match and role dropped, saying nothing; issue #88; a
    replay that joins a match needs every player replayed together, which does not exist yet)."""
    if sess.role is not None:
        raise HarnessError(EXIT_REFUSED, f"session {sess.id} was a multiplayer {sess.role}: "
                           "replaying a match is not supported yet", "replay a single-player "
                           "recording, or launch the match again by hand")


def _recorded_seed(sess: session.Session) -> int | None:
    """The seed a recording ran with: the launch's switch, or for an older record the -seed in
    its extra args. One rule for launch_request_for and require_seed (C88-3)."""
    return sess.switches.get("seed") or split_seed(list(sess.extra_args))[1]


_REPLAY_RUNTIME_MIN = 1800      # the launch's own default deadline, seconds


def launch_request_for(sess: session.Session, binary: str | None = None,
                       renderer: str | None = None, sound: bool | None = None):
    """Rebuild the LaunchRequest a session was started with (optionally another binary/renderer,
    and sound off with sound=False).

    An existing pilot is copied again from the source session's copy of the pilot as it was at
    launch (launcher.PILOT_AT_LAUNCH), or for an older record from its private prefs folder.
    """
    from .launcher import LaunchRequest  # noqa: PLC0415 - launcher imports channel imports record
    _refuse_unreplayable(sess)
    sw = sess.switches
    players = session.prefs_dir(sess) / "data" / "players"
    extra, _ = split_seed(list(sess.extra_args))
    return LaunchRequest(
        binary=binary or sess.binary, mission=sess.mission, mods=list(sess.mods),
        renderer=renderer or sess.renderer, width=sess.width, height=sess.height,
        skip_movies=sw.get("skip_movies", False), pilot_mode=sw.get("pilot_mode", "chooser"),
        pilot_name=sw.get("pilot_name", "HarnessPilot"),
        pilot_source=_replay_pilot_source(sess, players) if sw.get("pilot_mode") == "existing"
        else None,
        dismiss_popups=sw.get("dismiss_popups", False),
        skip_command_briefing=sw.get("skip_command_briefing", False),
        skip_briefing=sw.get("skip_briefing", False), campaign=sw.get("campaign"),
        noninteractive=sw.get("noninteractive", True), allow_eval=sess.allow_eval,
        extra_args=extra, kind=sess.kind, cwd=_replay_cwd(sess),
        # A record with no network field predates it: its engine ran on the real network, which
        # is also today's default (plan A QA CR-5/TA-10).
        network=sess.network or "real",
        # The same display, so a replay draws the way the recording did (QA XFK-4). A Linux
        # record without one predates the choice and ran on Xvfb; other systems have no choice.
        display=sess.display_server or ("xvfb" if platform.NAME == "linux" else "auto"),
        # The recorded seed, so the replay draws the same random numbers (an unseeded or older
        # record has none: 0 keeps the replay unseeded too, rather than inventing one).
        seed=_recorded_seed(sess) or 0,
        # Sound as recorded: a --sound session replayed silent changed without saying so (#88);
        # the caller turns it off by asking (replay --no-sound), never silently (C88-1)
        sound=sess.sound if sound is None else sound,
        # RenderDoc as recorded; on OpenGL (a replay may change the renderer) it is not possible.
        renderdoc=bool(sw.get("renderdoc")) and (renderer or sess.renderer) == "vulkan",
        # The runner's deadline, never below the 1800 s default (a long recording replayed under
        # it was ended mid-replay, C88-7; a short one carried exactly cut a slower replay short,
        # G88-1; replay() scales it for speed), and the Windows desktop choice, as recorded
        runtime_sec=max(_REPLAY_RUNTIME_MIN, sess.runtime_sec or 0), visible=sess.visible)


def _replay_cwd(sess: session.Session) -> str | None:
    """Return the working folder for a replay of `sess`: None (FS2PATH) only if it had none.

    WHY (cross-family review X-1): frame_stats and docs run from a shadow folder because their
    extra args make the engine write files into the working folder (-profile_write_file writes
    profiling.csv). Dropping cwd made the replay write those files into the user's FS2PATH. A
    shadow source gets a FRESH shadow folder: the old one belongs to the source session and may
    already be cleaned up. It is made from today's FS2PATH, where the launch looks for the mods
    and installs the bridge. Any other cwd is kept as it was.
    """
    if sess.cwd is None:
        return None
    shadows = paths.runtime_root() / "shadows"
    if not Path(sess.cwd).resolve().is_relative_to(shadows.resolve()):
        return sess.cwd
    paths.find_mods(sess.mods)        # the launch's refusal, before a folder is made for it
    return str(shadowdir.make(paths.fs2path(), shadows / secrets.token_hex(4)))


def _wait_state(sess: session.Session, want: str | None) -> None:
    """Block (bounded) until the session is in game state `want` (no-op when want is None)."""
    deadline = time.monotonic() + _STATE_WAIT_SEC
    while want is not None and _current_state(sess) != want:
        if time.monotonic() > deadline:
            from .channel import Channel  # noqa: PLC0415 - channel imports this module
            raise HarnessError(EXIT_TIMEOUT, f"replay: never reached {want} "
                               f"({Channel(sess).describe_heartbeat()})",
                               "the runs diverged, or the engine hung if stale; see the log")
        time.sleep(0.25)


_X_KINDS = frozenset({"keys", "click", "drag", "scroll", "move"})
_HOLD_SLACK_SEC = 30.0         # on top of the hold's own budget: loading, a slow frame
_HOLD_MAX_SEC = 3600.0         # the most a single hold may wait
_MIN_FPS = 5.0                 # frames per second assumed when a frame hold is budgeted


def _hold_for(sess: session.Session, ent: dict, align: str) -> tuple[dict, float] | None:
    """Return (hold, extra seconds) for re-issuing `ent` under `align`, or None for no hold.

    Only an entry taken in GS_STATE_GAME_PLAY is held. One taken under a popup (at.dialog, e.g.
    the answer to it) is held for a popup frame instead of a gameplay one (hold.dialog): the
    bridge would never release it on a gameplay frame while that popup is up, and sending it
    early would find no popup to answer. The budget comes from how far the replay is behind the
    stamp now, read from the heartbeat: mission seconds can take up to 10x longer in wall time at
    the lowest time compression (game._pilot_timeout's rule), and frames are assumed no slower
    than _MIN_FPS.
    """
    at = ent.get("at")
    if align == "wall" or not isinstance(at, dict) or at.get("state") != _GAMEPLAY:
        return None
    hb = _heartbeat(sess) or {}
    hold: dict[str, Any] = {}
    if isinstance(at.get("epoch"), int):
        hold["epoch"] = at["epoch"]
    # the heartbeat is read before the entry's run has begun when the replay has not restarted
    # yet: its clock and frame count belong to the run before, so the wait is sized from that
    # run's start (0) instead (QA FR6-3)
    later_run = isinstance(at.get("epoch"), int) and isinstance(hb.get("run_epoch"), int) \
        and hb["run_epoch"] < at["epoch"]
    if later_run:
        hb = {**hb, "mission_time": 0.0, "run_frames": 0}
    if align == "time" and isinstance(at.get("t"), (int, float)):
        hold["t"] = at["t"]
        now = hb.get("mission_time")
        behind = at["t"] - now if isinstance(now, (int, float)) else _HOLD_MAX_SEC / 10
        extra = max(0.0, behind) * 10
    elif align == "frame" and isinstance(at.get("run_frame"), int):
        # frames since the run began: earlier runs' frame counts differ between sessions (WP-6)
        hold["run_frame"] = at["run_frame"]
        now = hb.get("run_frames")
        behind = at["run_frame"] - now if isinstance(now, int) else _HOLD_MAX_SEC * _MIN_FPS
        extra = max(0, behind) / _MIN_FPS
    elif align == "frame" and isinstance(at.get("frame"), int):   # a stamp from before run_frame
        hold["frame"] = at["frame"]
        now = hb.get("gameplay_frames")
        behind = at["frame"] - now if isinstance(now, int) else _HOLD_MAX_SEC * _MIN_FPS
        extra = max(0, behind) / _MIN_FPS
    else:
        return None
    if at.get("dialog") is True:
        # held for a popup frame. Only an approximate stamp (keys, clicks: from a heartbeat that
        # can be a second old, QA FR1-7) also keeps its time as a fallback release; an exact one
        # (an answer the bridge stamped) must wait for its popup, which can come later in a
        # replay (QA FR2-2)
        hold = {"dialog": True, **hold} if at.get("approx") else \
            {"dialog": True, **({"epoch": hold["epoch"]} if "epoch" in hold else {})}
    return hold, min(extra, _HOLD_MAX_SEC) + _HOLD_SLACK_SEC


def _reissue_timeout(kind: str, args: dict) -> float:
    """Return the wall-clock budget for re-sending a journaled command: an advance gets the same
    budget observe.advance gives it (10x its seconds plus 30, or the until-only maximum when it
    has no seconds; QA CR-4: a flat 30 s timed out every until-only advance); anything else 30 s
    plus 10x its `seconds` if it has any (the rule replay always used: a pilot flies up to 60
    mission seconds; QA WP-1, a flat 30 s timed out every longer flight).
    """
    if kind == "advance":
        # the recorded bridge deadline is the recording caller's timeout plus 30 s: waiting that
        # timeout again keeps this side and the bridge's expiry from racing (QA FR1-2)
        dl = args.get("deadline_sec")
        if isinstance(dl, (int, float)) and not isinstance(dl, bool) and dl > 30:
            return float(dl) - 30
        sec = args.get("seconds")
        if isinstance(sec, (int, float)) and not isinstance(sec, bool):
            return float(sec) * 10 + 30
        from . import observe  # noqa: PLC0415 - observe -> channel -> this module
        return observe.ADVANCE_UNTIL_ONLY_SEC + 30
    sec = args.get("seconds", 0)
    return 30.0 + (float(sec) * 10 if isinstance(sec, (int, float)) and not isinstance(sec, bool)
                   else 0.0)


def _issue_held(sid: str, ent: dict, held: tuple[dict, float] | None) -> None:
    """Re-issue one entry, held by the bridge until its stamp when `held` is given.

    A keyboard or mouse action cannot be held in the engine, so a held `sync` command goes first
    and the action follows as soon as it is answered (a frame or two later)."""
    from . import channel, game  # noqa: PLC0415 - both import this module (journaling)
    if held is None:
        _issue(sid, ent["kind"], ent["args"])
        return
    with channel.holding(*held):
        if ent["kind"] in _X_KINDS:
            game.call(sid, "sync", {}, timeout=10)
        else:
            _issue(sid, ent["kind"], ent["args"])
    if ent["kind"] in _X_KINDS:
        _issue(sid, ent["kind"], ent["args"])


def _issue(sid: str, kind: str, args: dict) -> None:
    """Re-issue one journaled action. Eval actions go through the gated, audited verbs."""
    from . import game, xinput  # noqa: PLC0415 - both import this module (journaling)
    if kind == "keys":
        xinput.keys(sid, args["keys"], args.get("hold_ms", 0))
    elif kind == "click":
        xinput.click(sid, args["x"], args["y"], args.get("button", 1), args.get("double", False))
    elif kind == "drag":
        xinput.drag(sid, tuple(args["from"]), tuple(args["to"]), args.get("button", 1))
    elif kind == "scroll":
        xinput.scroll(sid, args["x"], args["y"], args["clicks"])
    elif kind == "move":
        xinput.move(sid, args["x"], args["y"])
    elif kind == "lua":
        game.lua(sid, args["code"])
    elif kind == "post_event":
        game.post_event(sid, args["name"])
    elif kind == "sexp":
        game.sexp(sid, args["expr"], args.get("mode", "eval"))
    else:
        game.call(sid, kind, args, timeout=_reissue_timeout(kind, args))


def _runnable(entries: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Order a journal by issue time and split it: (to re-issue, skipped, uncertain).

    Order (cross-family review Y-5): entries are appended when their reply arrives, so a slow
    command issued first can be written after a fast one issued later. Replay sorts by the issue
    time `t` (then the channel seq) instead of trusting append order.
    Selection (QA SL-11, ruling R6): outcome "ok" is re-issued; "taken_unknown" (the bridge took
    it, then the caller timed out) may have run, so it is re-issued AND listed in `uncertain`;
    every other outcome, including "withdrawn" and the older undifferentiated "timeout", did
    not run and is listed in `skipped`. A line without an outcome predates outcomes (journaled
    before sending, fate unknown) and is re-issued, as replay always did.
    `index` in both lists is the entry's line number in the journal.
    """
    order = sorted(enumerate(entries), key=lambda ie: (ie[1]["t"], ie[1].get("seq", 0)))
    keep, skipped, uncertain = [], [], []
    for i, e in order:
        outcome = e.get("outcome", "ok")
        if outcome in ("ok", "taken_unknown"):
            keep.append(e)
            if outcome == "taken_unknown":
                uncertain.append({"index": i, "kind": e["kind"]})
        else:
            skipped.append({"index": i, "kind": e["kind"], "outcome": outcome})
    return keep, skipped, uncertain


def _abort(launched: dict, err: BaseException) -> BaseException:
    """Stop the replay's own session after a failure; return the exception to raise, naming it.

    WHY (QA SL-9, TA-8): without this the launched engine kept running, holding a session slot
    with no id in the error, until its runtime cap. A failed stop is added to the hint, never
    allowed to replace the original error. Cancellation (ruling R3: SystemExit from fsoctl's
    SIGTERM handler, KeyboardInterrupt) also stops the session, and is returned unchanged so the
    process still exits the way the signal asked.
    """
    from . import launcher  # noqa: PLC0415 - launcher imports channel imports record
    new, stop_note = launched["id"], ""
    try:
        launcher.stop(new)
    except HarnessError as e:
        stop_note = f"; stopping session {new} also failed ({e.message}): run `fsoctl stop {new}`"
    if not isinstance(err, Exception):
        return err
    if isinstance(err, HarnessError):
        err.hint = (err.hint or "") + stop_note
        return err.with_launch(launched)
    return HarnessError(EXIT_USAGE, f"replay stopped: {type(err).__name__}: {err}",
                        "the journal entry may be malformed; see `fsoctl journal`" + stop_note
                        ).with_launch(launched)


def check_align(align: str) -> str:
    """Return a valid replay alignment or raise EXIT_USAGE."""
    if align not in ALIGNS:
        raise HarnessError(EXIT_USAGE, f"bad align {align!r}", f"use one of {', '.join(ALIGNS)}")
    return align


def replay(source_sid: str, speed: float = 1.0, binary: str | None = None,  # noqa: PLR0913
           renderer: str | None = None, align: str = "time", *,
           sound: bool | None = None) -> dict:
    """Launch a new session like `source_sid` and re-issue its journal; return the new id.

    align (ALIGNS): "time" or "frame" hold each entry that carries a gameplay stamp until the
    recorded mission time or frame (the bridge holds it; the wall-clock wait is skipped for it);
    entries without one, and every entry under "wall", wait for their wall-clock offset.
    Returns {"id", "replayed", "held", "align", "skipped", "uncertain", "note"} (see _runnable),
    with "repeatability", "released_late" (null when the log could not be read, and
    "released_late_unread" when it may be short) and the new launch's own "warnings".
    On any failure after the launch the new session is stopped and the error carries its id, and
    the launch's warnings as "launch_warnings", in details. sound=False replays a --sound
    recording silent (the escape when its sound cannot start; None keeps the recording's).
    --require-seed: call require_seed() first (the CLI does).
    """
    from . import launcher  # noqa: PLC0415 - launcher imports channel imports record
    check_align(align)
    entries, skipped, uncertain = _runnable(load(source_sid))
    plan = offsets(entries, speed)
    # The recording's record is read HERE and never again: the launch below cleans up finished
    # sessions older than a day, and the recording can be one of them (QA HF-1: a replay that
    # had run ended in "no session <source>" with its engine left running).
    source = session.load(source_sid)
    req = launch_request_for(source, binary, renderer, sound)
    if plan:
        # the deadline covers what this replay will take, plus slack, and never less than the
        # recording's own (G88-1). Under align time or frame, held entries wait for their
        # recorded mission time whatever the speed, so speed above 1 does not shorten the span
        # (W88-2). _SPEED_MIN keeps 1/speed bounded (H88-1).
        span = entries[-1]["t"] - entries[0]["t"]
        need = plan[-1] if align == "wall" else span / min(speed, 1.0)
        req.runtime_sec = max(req.runtime_sec, math.ceil(need) + _REPLAY_SLACK_SEC)
    try:
        launched = launcher.launch(req)
    except HarnessError as e:
        if req.sound:
            # the launch's sound errors say "launch without --sound", which replay has no
            # flag for; name the one it has, worded so it is not read as the cause of every
            # error (G88-2, H88-2)
            e.hint = (f"{e.hint}; " if e.hint else "") + ("if the sound is what failed, replay "
                                                         "with --no-sound (no_sound=true)")
        raise
    new = launched["id"]
    held_n = 0
    try:
        sess = session.load(new)
        start = time.monotonic()
        for entry, at in zip(entries, plan, strict=True):
            held = _hold_for(sess, entry, align)
            if held is None:
                time.sleep(max(0.0, start + at - time.monotonic()))
            else:
                held_n += 1
            _wait_state(sess, entry.get("state"))
            _issue_held(new, entry, held)
    except BaseException as e:   # every failure AND cancellation stops the session (R3); re-raised
        err = _abort(launched, e)
        if err is e:
            raise
        raise err from e
    if sound is False and source.sound:
        # the run being repeated had sound and this one has none: say so (W88-1)
        launched["warnings"] = [*(launched.get("warnings") or []), "recorded with --sound, "
                                "replayed silent (--no-sound): audio timing differs"]
    was, now = _hook_names(source), _hook_names(sess)
    if was is not None and now is not None and was != now:
        # the hook list also depends on whether api_docs has made the build's reference: a
        # replay after that can write kinds of record the recording could not (and the reverse)
        launched["warnings"] = [*(launched.get("warnings") or []), "the recording and this "
                                "replay were not handed the same engine hooks ("
                                + ", ".join(sorted(was ^ now)) + " in one only): "
                                "their event records differ in kind"]
    return {"id": new, "replayed": len(entries), "held": held_n, "align": align,
            "sound": launched.get("sound"),
            "skipped": skipped, "uncertain": uncertain,
            "repeatability": launched.get("repeatability"),
            "warnings": launched.get("warnings") or [],
            **(_released_late(new) if held_n else {"released_late": []}), "note": REPLAY_NOTE}


def require_seed(source_sid: str, binary: str | None = None) -> None:
    """--require-seed for replay (issue #88): refuse, before the launch, a recording that ran
    unseeded or a build that cannot take its seed. The CLI (and so the MCP tool) runs it before
    replay(); a Python caller calls it."""
    from . import launcher  # noqa: PLC0415 - launcher imports channel imports record
    # the seed as launch_request_for reads it; not by calling it, which may make a shadow folder
    sess = session.load(source_sid)
    _refuse_unreplayable(sess)                    # before "unseeded", which would mislead (C88-2)
    if sess.kind != "game":
        raise HarnessError(EXIT_REFUSED, f"session {source_sid} is a {sess.kind} session, which "
                           "takes no seed (--require-seed)", "drop --require-seed")
    if not _recorded_seed(sess):
        raise HarnessError(EXIT_REFUSED, f"session {source_sid} ran unseeded, so its replay "
                           "cannot repeat its random numbers (--require-seed)",
                           "record again on a build that takes -seed")
    if (sess.switches.get("features") or {}).get("scanned") is False:
        # a seed was asked of a build that could not be scanned: whether it took it is unknown
        raise HarnessError(EXIT_REFUSED, f"session {source_sid}'s build could not be scanned, so "
                           "whether it took its seed is unknown (--require-seed)",
                           "record again on an unpacked build")
    launcher.check_takes_seed(binary or sess.binary)


def _hook_names(sess: session.Session) -> set | None:
    """Return the names of the optional hooks a session was handed, or None when its record
    holds no list (a record from before the list was kept, a file that could not be scanned).
    Only names count: this runs after the replay, outside the block that stops its session on
    an error, so a damaged record must not raise here (QA HW-8)."""
    hooks = sess.switches.get("hooks")
    return {h for h in hooks if isinstance(h, str)} if isinstance(hooks, list) else None


_LATE_MAX = 200


def _released_late(sid: str) -> dict:
    """Return {"released_late": records}: the holds the bridge released or dropped off their
    moment: run in a later run of the mission than recorded (hold_released_late), released by
    their time with no popup up (hold_released_by_time), or expired (hold_expired). When the log
    could not be read the value is None, and when records of it are lost or left out the list may
    be short: "released_late_unread" says why (issue #105). Replay's own outcome does not depend
    on this read (QA FR1-4), so a log that cannot be read raises nothing here."""
    from . import observe  # noqa: PLC0415 - observe -> channel -> this module
    try:
        r = observe.events(sid, 0, _LATE_MAX, ["hold_released_late", "hold_expired",
                                               "hold_released_by_time"])
    except (HarnessError, OSError, subprocess.SubprocessError) as e:
        return {"released_late": None, "released_late_unread": getattr(e, "message", str(e))}
    out: dict = {"released_late": [
        {k: e.get(k) for k in ("k", "seq", "epoch", "run_epoch", "hold_t", "t")}
        for e in r["events"]]}
    if r["dropped"] or r["first"] > 1:
        out["released_late_unread"] = "the event log has lost records, so one may be missing"
    elif r.get("bridge_faults"):
        out["released_late_unread"] = ("the harness's bridge met an error in this session, so one "
                                       f"may be missing: {r['bridge_faults']}")
    elif len(r["events"]) >= _LATE_MAX:
        out["released_late_unread"] = f"only the first {_LATE_MAX} are listed"
    return out


def _cfg_journal(p: argparse.ArgumentParser) -> None:
    """Add the `journal` verb's arguments."""
    p.add_argument("id")


@register("journal", "list the actions recorded for a session", _cfg_journal)
def _cli_journal(args: argparse.Namespace) -> dict:
    """CLI wrapper for load()."""
    if not session.run_dir(session.load(args.id)).exists():
        raise HarnessError(EXIT_NOT_FOUND, f"no session {args.id}", "use `fsoctl list`")
    return {"entries": load(args.id)}


def _cfg_replay(p: argparse.ArgumentParser) -> None:
    """Add the `replay` verb's arguments."""
    p.add_argument("source_id")
    p.add_argument("--speed", type=float, default=1.0,
                   help="2 = twice as fast; at least 0.01 (100 times slower)")
    p.add_argument("--binary", help="replay on another engine build")
    p.add_argument("--renderer", choices=("opengl", "vulkan"))
    p.add_argument("--align", choices=ALIGNS, default="time",
                   help="time (default): hold each gameplay action until its recorded mission "
                   "time; frame: until its gameplay frame; wall: recorded wall-clock offsets")
    p.add_argument("--require-seed", action="store_true",
                   help="refuse an unseeded recording or a build that cannot take the seed")
    p.add_argument("--no-sound", action="store_true",
                   help="replay a --sound recording silent (when its sound cannot start)")
    p.add_argument("--checks", metavar="FILE", help="a check file (guide checks): the reply also "
                   "has its verdict on the new run so far")


@register("replay", "launch a new session and re-issue a recorded session's actions", _cfg_replay)
def _cli_replay(args: argparse.Namespace) -> dict:
    """CLI wrapper for replay()."""
    from . import checks  # noqa: PLC0415 - checks imports channel, which imports this module
    wanted = checks.load(args.checks) if args.checks else None     # refused before the launch
    if args.require_seed:
        require_seed(args.source_id, args.binary)
    out = replay(args.source_id, args.speed, args.binary, args.renderer, args.align,
                 sound=False if args.no_sound else None)
    if wanted is not None:
        try:
            out["checks"] = checks.judge_or_error(out["id"], wanted)
        except BaseException:       # cancelled: nobody gets the id, so the session must not stay
            from . import launcher  # noqa: PLC0415 - launcher imports channel imports record
            launcher._stop_on_cancel(out["id"])
            raise
    return out
