"""What an engine build offers, read from the binary itself: command-line flags, Lua hooks and
a few Lua library functions.

WHY read the binary: the bridge must never ask the engine for a hook the build lacks.
engine.addHook with an unknown name is not a false return; it raises LuaError (engine.cpp
addHook, "Invalid hook name"), which shows the Lua error dialog and, under -noninteractive,
ends the session. Hook and flag names are string literals in the engine (global_hooks.cpp
Factory("On Ship Damage", ...), cmdline.cpp cmdline_parm("-seed", ...)), so a build that has
one holds the exact name as a NUL-terminated string. A name is counted only when it stands
alone between two NULs, so the same words inside a longer string (a hook's help text) never
count; a compiler that merged the name into the tail of a longer string would make it read as
absent, which only costs a feature, never a session. Library functions (LUA_NAMES) are the same
case: reading a name a library lacks is a fatal "Could not find index" (scripting/ade.cpp), and
each is a string literal (ADE_FUNC's name).

The scan reads the file once per (path, size, modification time) and keeps the answer in
<runtime root>/engine-features.json, so a known build's image is not scanned again.
"""
import hashlib
import json
import mmap
import os
import secrets
from pathlib import Path

from . import paths, release

# Flags the harness's repeatability report reads. -seed is on master; the others are FSO PR
# #7897 (headless fixed-step runs), not merged when this was written (2026-12-05).
FLAGS = ("-seed", "-headless", "-fixed_dt", "-max_sim_time", "-sim_result")
# Hooks the bridge subscribes to with engine.addHook when the build has them (fsoharness.lua
# H.install_hooks). On Ship Damage is FSO PR #7894, merged 2026-11-07 (49464c56f).
HOOKS = ("On Ship Damage", "On Ship Death Started", "On Ship Arrive", "On Ship Depart",
         "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
         "On Mission About To End", "On Load Complete", "On State End")
# Library functions the bridge calls only when the build has them (issue #60 review, FR-2): a
# name a Lua library lacks is a fatal "Could not find index" (scripting/ade.cpp), so an `and`
# guard in Lua cannot test for one. mn.hasCommandBriefing is 2022-08, mn.isRedAlertMission
# 2020-08; both are plain strings in the engine image (the ADE_FUNC names).
LUA_NAMES = ("hasCommandBriefing", "isRedAlertMission")
_CACHE = "engine-features.json"
_FORMAT = "3"
_CACHE_MAX_ENTRIES = 64        # builds remembered; the oldest entries go first


def _key(binary: Path) -> str:
    """Return the cache key for a binary: its resolved path, size, modification time, and a digest
    of the names looked for (FLAGS, HOOKS, LUA_NAMES).
    WHY the digest: a cached answer lists only the names that were looked for
    when it was made, so after fsoctl adds a hook or flag a cached build would report the new name
    missing for good (QA CR-6, 2026-12-05)."""
    st = binary.stat()
    # _FORMAT: bumped when the cached answer's shape changes ("scanned" added, QA FR6-1; "lua"
    # added 2026-12-16)
    names = hashlib.sha256("\0".join((_FORMAT, *FLAGS, *HOOKS, *LUA_NAMES)).encode()
                           ).hexdigest()[:12]
    return f"{binary.resolve()}|{st.st_size}|{st.st_mtime_ns}|{names}"


def scan_bytes(data) -> dict:
    """Return {"flags": {name: bool}, "hooks": [names], "lua": [names], "scanned": bool} for an
    engine image (bytes or mmap).
    scanned is False when none of the names was found. That is read as a file
    that hides its strings (a packed AppImage keeps the engine in a compressed squashfs, a wrapper
    script has none), not as an engine that lacks every one of them (QA FR6-1)."""
    def has(name: str) -> bool:
        return data.find(b"\0" + name.encode() + b"\0") >= 0
    flags = {f: has(f) for f in FLAGS}
    hooks = [h for h in HOOKS if has(h)]
    lua = [n for n in LUA_NAMES if has(n)]
    return {"flags": flags, "hooks": hooks, "lua": lua,
            "scanned": any(flags.values()) or bool(hooks) or bool(lua)}


def _scan_file(binary: Path) -> dict:
    """Scan one binary file (memory-mapped: a debug build can be hundreds of MB)."""
    with open(binary, "rb") as f:
        if os.fstat(f.fileno()).st_size == 0:
            return scan_bytes(b"")
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            return scan_bytes(m)


def _load_cache(path: Path) -> dict:
    """Return the cache file's entries, or {} when it is missing or unreadable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _store(path: Path, entries: dict) -> None:
    """Write the cache atomically (temp file + rename); a failure only loses the cache."""
    if len(entries) > _CACHE_MAX_ENTRIES:
        entries = dict(list(entries.items())[-_CACHE_MAX_ENTRIES:])
    tmp = path.with_name(f".{_CACHE}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(entries), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)


def of(binary: str) -> dict:
    """Return what the build at `binary` offers: {"flags": {...}, "hooks": [...], "lua": [...],
    "scanned": bool}.

    An unreadable binary gives no flags, hooks or library names (the launch's own binary check
    reports that case); the bridge then uses nothing optional.
    """
    b = Path(release.engine_of(binary)[0] or binary)     # AppRun holds none of these strings
    try:
        key = _key(b)
    except OSError:
        return {"flags": dict.fromkeys(FLAGS, False), "hooks": [], "lua": [], "scanned": False}
    cache = paths.runtime_root() / _CACHE
    entries = _load_cache(cache)
    hit = entries.get(key)
    if isinstance(hit, dict) and isinstance(hit.get("flags"), dict) and isinstance(
            hit.get("hooks"), list) and isinstance(hit.get("lua"), list):
        return hit
    try:
        found = _scan_file(b)
    except (OSError, ValueError):
        return {"flags": dict.fromkeys(FLAGS, False), "hooks": [], "lua": [], "scanned": False}
    entries.pop(key, None)
    entries[key] = found
    _store(cache, entries)
    return found


def repeatability(seed: int | None, extra_args: list[str], feats: dict,
                  multiplayer: bool = False) -> dict:
    """Say how far a session's results can repeat, and why not further.

    level: "multiplayer" (the engine seeds from the netgame and ignores -seed), "unseeded",
    "seeded" (same seed, build, mods and commands: the main random stream repeats, but frame
    times still come from the wall clock), or "fixed_step" (-headless and -fixed_dt passed to a
    build that has them, with a seed: the engine's best case).
    """
    lowered = [a.lower() for a in extra_args]
    flags = feats.get("flags", {})
    fixed = ("-headless" in lowered and "-fixed_dt" in lowered and flags.get("-headless")
             and flags.get("-fixed_dt"))
    notes: list[str] = []
    if multiplayer:
        level = "multiplayer"
        notes.append("multiplayer seeds from the netgame; -seed is not passed")
    elif not seed:
        level = "unseeded"
        notes.append("no seed: the engine seeds from the clock, so every run differs")
    elif fixed:
        level = "fixed_step"
    else:
        level = "seeded"
        notes.append("frame times come from the wall clock, and drawing a frame draws from the "
                     "same random stream as the AI, so runs drift apart; `diverge` shows where")
    if seed and not multiplayer:
        notes.append("on engines without FSO PR #7893, -seed does not cover the AI's static "
                     "random table, table random ranges or a few shuffles")
    if feats.get("scanned") is False:
        notes.append("the build could not be scanned (a script, or an AppImage, which keeps its "
                     "engine compressed), so "
                     "its optional engine hooks are off: no deaths, arrivals, departures, messages "
                     "or damage in events or as advance interrupts, no final look at a mission's "
                     "end, Lua's math.random is not "
                     "reseeded per mission, a restart early in a mission can go unnoticed, and "
                     "summary has no termination; skip_command_briefing does not skip a "
                     "fiction viewer, nor go to a red alert screen after the command briefing; "
                     "a seed is passed only when you give one")
    elif not (flags.get("-headless") and flags.get("-fixed_dt")):
        notes.append("this build has no -headless/-fixed_dt (FSO PR #7897)")
    return {"level": level, "seed": seed if not multiplayer else None, "notes": notes}
