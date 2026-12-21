"""What an engine build offers, read from the binary itself: command-line flags, Lua hooks and
the Lua API names a launch option needs (LUA_NAMES).

WHY read the binary: the bridge must never ask the engine for a hook the build lacks.
engine.addHook with an unknown name is not a false return; it raises LuaError (engine.cpp
addHook, "Invalid hook name"), which shows the Lua error dialog and, under -noninteractive,
ends the session. Flag and Lua API names are literals the engine keeps a pointer to
(cmdline.cpp cmdline_parm("-seed", ...); ade.h's entries), so a build that has one holds the
exact name as a NUL-terminated string. A name is counted only when it stands alone between two
NULs, so the same words inside a longer string (a hook's help text) never count; a compiler
that merged the name into the tail of a longer string would make it read as absent. For a flag
that only costs a feature; for a LUA_NAMES entry it refuses the launch option that needs it
(issue #74: `--campaign` without AllowedInCampaign), and the refusal says it comes from this
scan. No other FSO string ends in "AllowedInCampaign" today (QA CR-6, checked in the engine
source 2026-12-19).

Hook names are different: a hook is registered with its name as a string object
(Hook<...>::Factory("On Ship Damage", ...) in global_hooks.cpp, missionmessage.cpp and
hudmessage.cpp), which an optimizing compiler may build in pieces with no literal left in the
file. So for hooks a find is evidence and a miss is not ("On Message Received" in two GCC
release builds, probe-results section 31): the launch completes the scan's list from the
build's own reference when there is one (launcher._hooks_for, docs.reference_hooks).

The scan reads the file once per (path, inode, size, modification and change time) and keeps
the answer in <runtime root>/engine-features.json, so a known build's image is not scanned
again. The answer also carries the file's content hash ("sha12", the name docs gives the build's
API reference) and its stamp ("stamp"), both from the one open file (issue #51).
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
# H.install_hooks). On Ship Damage is FSO PR #7894, merged 2026-11-07 (49464c56f); On Mission
# Goal Status Changed is FSO PR #6534, 2025-01-18 (bcea174509).
HOOKS = ("On Ship Damage", "On Ship Death Started", "On Ship Arrive", "On Ship Depart",
         "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
         "On Mission About To End", "On Load Complete", "On State End",
         "On Mission Goal Status Changed")
# The hooks only a multiplayer standalone uses (issue #89). It runs no gameplay frames, where the
# bridge looks at goals once a second, so its goals come from this hook; every other session has
# the look, and the hook would write each goal twice.
STANDALONE_HOOKS = ("On Mission Goal Status Changed",)
# Lua API names a launch option needs, looked for the same way (ADE names are string literals).
# AllowedInCampaign (a ship or weapon class field, 2023-08) is read by --campaign's briefing
# records; on an older engine that read ends the session (issue #74). Probed 2026-12-19: present
# in a 26.1 build, absent from a 3.8.1 one (whose `ShipClasses` library name is found).
LUA_NAMES = ("AllowedInCampaign",)
_CACHE = "engine-features.json"
_FORMAT = "5"
_CACHE_MAX_ENTRIES = 64        # builds remembered; the oldest entries go first


def hooks_for(role: str | None) -> tuple[str, ...]:
    """Return the hooks of HOOKS a session with this multiplayer role (None: no match) uses, in
    the same order. What a launch hands the bridge, and what it says is missing, are both
    counted against this: a player's session lacks nothing on a build without a hook that only
    a standalone would have subscribed to."""
    return tuple(h for h in HOOKS if role == "standalone" or h not in STANDALONE_HOOKS)


def _key(binary: Path) -> str:
    """Return the cache key for a binary: its resolved path, device, inode, size, modification and
    change times, and a digest of FLAGS, HOOKS and LUA_NAMES. WHY the digest: a cached answer
    lists only the names that were looked for when it was made, so after fsoctl adds a hook or
    flag a cached build would report the new name missing for good (QA CR-6, 2026-12-05)."""
    st = binary.stat()
    # _FORMAT: bumped when the cached answer's shape changes ("scanned" added, QA FR6-1; "sha12"
    # and "stamp", issue #51; "names", issue #74)
    looked_for = "\0".join((_FORMAT, *FLAGS, *HOOKS, *LUA_NAMES))
    names = hashlib.sha256(looked_for.encode()).hexdigest()[:12]
    # device, inode and change time too: the answer now names the build's API reference and
    # carries the stamp, so a same-size replacement with its modification time kept (cp -p, an
    # archive) must not reuse the old one, nor a remount the old device (issue #51 QA FR-3,
    # FR2-3). On Linux ctime cannot be set from user space; on Windows st_ctime is the creation
    # time, which SetFileTime can set, so an in-place same-size rewrite that restores both times
    # there reuses the old scan: an accepted hole (FR2-7).
    return (f"{binary.resolve()}|{st.st_dev}|{st.st_ino}|{st.st_size}|{st.st_mtime_ns}|"
            f"{st.st_ctime_ns}|{names}")


SHA_DIGITS = 12                   # hex digits of sha256 that name a build (docs.cache_dir)


def file_sha12(path: Path) -> str:
    """The first SHA_DIGITS hex digits of a file's sha256 (read in 1 MiB chunks): a build's name,
    under which docs files its reference. The scan below computes the same digest in its own read
    of the file (one pass), and a test pins the two equal (issue #51 QA FR-1, FR2-11)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:SHA_DIGITS]


def stamp_of(st: os.stat_result) -> list[int]:
    """[device, inode, size, mtime_ns]: a running executable cannot be rewritten in place on
    Linux, so a replacement is a new inode even when its size and time match (QA CR-3)."""
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def scan_bytes(data) -> dict:
    """Return {"flags": {name: bool}, "hooks": [names], "names": {name: bool}, "scanned": bool}
    for an engine image
    (bytes or mmap). scanned is False when none of the names was found. That is read as a file
    that hides its strings (a packed AppImage keeps the engine in a compressed squashfs, a wrapper
    script has none), not as an engine that lacks every one of them (QA FR6-1)."""
    def has(name: str) -> bool:
        return data.find(b"\0" + name.encode() + b"\0") >= 0
    flags = {f: has(f) for f in FLAGS}
    hooks = [h for h in HOOKS if has(h)]
    names = {n: has(n) for n in LUA_NAMES}
    return {"flags": flags, "hooks": hooks, "names": names,
            "scanned": any(flags.values()) or bool(hooks)}


def _scan_file(binary: Path) -> dict:
    """Scan one binary file (memory-mapped: a debug build can be hundreds of MB). The result also
    carries "sha12" (file_sha12's digest of the same bytes: docs files a build's API reference
    under it, and a launch records it so a session's reference is found by the engine it started,
    issue #51 QA CR-1) and "stamp", from the same open file, so the hash and the stamp describe
    one file even if the path is replaced meanwhile (QA FR-2). Taken here because the scan reads
    the whole file anyway, and the answer is cached per build."""
    with open(binary, "rb") as f:
        st = os.fstat(f.fileno())
        if st.st_size == 0:
            found, digest = scan_bytes(b""), hashlib.sha256(b"")
        else:
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
                found, digest = scan_bytes(m), hashlib.sha256(m)
    return {**found, "sha12": digest.hexdigest()[:SHA_DIGITS], "stamp": stamp_of(st)}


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
    """Return what the build at `binary` offers: {"flags": {...}, "hooks": [...], "names": {...},
    "scanned", "sha12", "stamp"} (the last two only when the file could be read).

    An unreadable binary gives no flags and no hooks (the launch's own binary check reports
    that case); the bridge then subscribes to nothing optional.
    """
    b = Path(release.engine_of(binary)[0] or binary)     # AppRun holds none of these strings
    try:
        key = _key(b)
    except OSError:
        return {"flags": dict.fromkeys(FLAGS, False), "hooks": [],
                "names": dict.fromkeys(LUA_NAMES, False), "scanned": False}
    cache = paths.runtime_root() / _CACHE
    entries = _load_cache(cache)
    hit = entries.get(key)
    if _usable(hit):
        return hit
    try:
        found = _scan_file(b)
    except (OSError, ValueError):
        return {"flags": dict.fromkeys(FLAGS, False), "hooks": [],
                "names": dict.fromkeys(LUA_NAMES, False), "scanned": False}
    entries.pop(key, None)
    entries[key] = found
    _store(cache, entries)
    return found


def _usable(hit) -> bool:
    """True when a cached answer has the shape of() promises. An entry of another shape is
    scanned again, never read: the launch decides on these fields, and a damaged one ended it
    in a traceback at every launch of that file (QA CR-5: a "names" that is not a dict; QA
    HF-3: a list or a number inside "hooks", a "scanned" that is missing, which read as
    scanned, a "sha12" that is not a string; QA HW-3: a "stamp" that is not four numbers,
    which raised after the engine had started and left it running). Every answer that is
    stored came from a file that was read, so it has both "sha12" and "stamp"."""
    if not (isinstance(hit, dict) and isinstance(hit.get("flags"), dict)
            and isinstance(hit.get("names"), dict) and isinstance(hit.get("hooks"), list)
            and isinstance(hit.get("scanned"), bool) and isinstance(hit.get("sha12"), str)):
        return False
    stamp = hit.get("stamp")
    return (all(isinstance(h, str) and h in HOOKS for h in hit["hooks"])
            and isinstance(stamp, list) and len(stamp) == 4
            and all(isinstance(n, int) and not isinstance(n, bool) for n in stamp))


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
                     "summary has no termination; a seed is passed only when you give one")
    elif not (flags.get("-headless") and flags.get("-fixed_dt")):
        notes.append("this build has no -headless/-fixed_dt (FSO PR #7897)")
    return {"level": level, "seed": seed if not multiplayer else None, "notes": notes}
