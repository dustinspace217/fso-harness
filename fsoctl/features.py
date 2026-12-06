"""What an engine build offers, read from the binary itself: command-line flags and Lua hooks.

WHY read the binary: the bridge must never ask the engine for a hook the build lacks.
engine.addHook with an unknown name is not a false return; it raises LuaError (engine.cpp
addHook, "Invalid hook name"), which shows the Lua error dialog and, under -noninteractive,
ends the session. Hook and flag names are string literals in the engine (global_hooks.cpp
Factory("On Ship Damage", ...), cmdline.cpp cmdline_parm("-seed", ...)), so a build that has
one holds the exact name as a NUL-terminated string. A name is counted only when it stands
alone between two NULs, so the same words inside a longer string (a hook's help text) never
count; a compiler that merged the name into the tail of a longer string would make it read as
absent, which only costs a feature, never a session.

The scan reads the file once per (path, size, modification time) and keeps the answer in
<runtime root>/engine-features.json, so a launch of a known build costs one stat.
"""
import hashlib
import json
import mmap
import os
import re
import secrets
from pathlib import Path

from . import paths

# Flags the harness's repeatability report reads. -seed is on master; the others are FSO PR
# #7897 (headless fixed-step runs), not merged when this was written (2026-12-05).
FLAGS = ("-seed", "-headless", "-fixed_dt", "-max_sim_time", "-sim_result")
# Hooks the bridge subscribes to with engine.addHook when the build has them (fsoharness.lua
# H.install_hooks). On Ship Damage is FSO PR #7894, merged 2026-11-07 (49464c56f).
HOOKS = ("On Ship Damage", "On Ship Death Started", "On Ship Arrive", "On Ship Depart",
         "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
         "On Mission About To End", "On Load Complete")
_CACHE = "engine-features.json"
_FORMAT = "2"
_CACHE_MAX_ENTRIES = 64        # builds remembered; the oldest entries go first


def _key(binary: Path) -> str:
    """Return the cache key for a binary: its resolved path, size, modification time, and a digest
    of FLAGS and HOOKS. WHY the digest: a cached answer lists only the names that were looked for
    when it was made, so after fsoctl adds a hook or flag a cached build would report the new name
    missing for good (QA CR-6, 2026-12-05)."""
    st = binary.stat()
    # _FORMAT: bumped when the cached answer's shape changes ("scanned" added, QA FR6-1)
    names = hashlib.sha256("\0".join((_FORMAT, *FLAGS, *HOOKS)).encode()).hexdigest()[:12]
    return f"{binary.resolve()}|{st.st_size}|{st.st_mtime_ns}|{names}"


def scan_bytes(data) -> dict:
    """Return {"flags": {name: bool}, "hooks": [names], "scanned": bool} for an engine image
    (bytes or mmap). scanned is False when none of the names was found: every engine this harness
    supports has -seed and On Mission About To End, so finding nothing means the file hides its
    strings (a Linux release AppImage keeps the engine in a compressed squashfs), not that the
    build lacks them all (QA FR6-1)."""
    def has(name: str) -> bool:
        return data.find(b"\0" + name.encode() + b"\0") >= 0
    flags = {f: has(f) for f in FLAGS}
    hooks = [h for h in HOOKS if has(h)]
    return {"flags": flags, "hooks": hooks, "scanned": any(flags.values()) or bool(hooks)}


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


_LAUNCHER_READ_MAX = 4096       # bytes of a launcher script read to find its engine
_APPRUN_EXEC = re.compile(r'exec\s+"?\$\{?HERE\}?"?/(bin/fs2_open_[^\s"]+)')


def engine_file(binary: Path) -> Path:
    """Return the file to scan for `binary`: itself, or, when it is the launcher script of an
    unpacked release (AppRun, which runs bin/fs2_open_* beside it with the same arguments), the
    engine that script starts. The script holds none of the engine's strings, so scanning it
    would find nothing. Used for the feature scan only: crash_report, --sound and the api_docs
    cache still go by the launched path (their gaps for an AppRun session: fso-harness DEF-Q-05).
    A script whose engine cannot be found is returned as it is (and then reads as unscanned)."""
    try:
        with open(binary, "rb") as f:
            head = f.read(_LAUNCHER_READ_MAX)
        if not head.startswith(b"#!"):
            return binary
        here = binary.resolve().parent
        m = _APPRUN_EXEC.search(head.decode("utf-8", errors="replace"))
        if m and (here / m.group(1)).is_file():
            return here / m.group(1)
        # only a file named AppRun gets the guess: another wrapper script may run some other
        # engine, and a wrong scan hands the bridge hooks that engine lacks (QA FR10-3)
        if binary.name != "AppRun" or not (here / "bin").is_dir():
            return binary
        found = sorted((here / "bin").glob("fs2_open_*"))
    except OSError:
        return binary
    return found[0] if len(found) == 1 else binary


def of(binary: str) -> dict:
    """Return what the build at `binary` offers: {"flags": {...}, "hooks": [...]}.

    An unreadable binary gives no flags and no hooks (the launch's own binary check reports
    that case); the bridge then subscribes to nothing optional.
    """
    b = engine_file(Path(binary))
    try:
        key = _key(b)
    except OSError:
        return {"flags": dict.fromkeys(FLAGS, False), "hooks": [], "scanned": False}
    cache = paths.runtime_root() / _CACHE
    entries = _load_cache(cache)
    hit = entries.get(key)
    if isinstance(hit, dict) and isinstance(hit.get("flags"), dict) and isinstance(
            hit.get("hooks"), list):
        return hit
    try:
        found = _scan_file(b)
    except (OSError, ValueError):
        return {"flags": dict.fromkeys(FLAGS, False), "hooks": [], "scanned": False}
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
        notes.append("the build could not be scanned (an AppImage keeps its engine compressed), so "
                     "its optional engine hooks are off: no deaths, arrivals, departures, messages "
                     "or damage in events or as advance interrupts, Lua's math.random is not "
                     "reseeded per mission, a restart early in a mission can go unnoticed, and "
                     "summary has no termination; a seed is passed only when you give one")
    elif not (flags.get("-headless") and flags.get("-fixed_dt")):
        notes.append("this build has no -headless/-fixed_dt (FSO PR #7897)")
    return {"level": level, "seed": seed if not multiplayer else None, "notes": notes}
