"""api_docs: the engine's own reference for the exact build in use, cached per build and mod set.

-output_sexps / -output_script_lua / -output_script_json make the engine write sexps.html,
scripting.lua and scripting.json into its working directory within seconds of starting, and keep
running (probe results section 0). The run uses a shadow working folder so the files never land in
FS2PATH. Once the files exist and their sizes hold still, the engine is asked to quit cleanly, each
file is checked for its known ending, and the set is copied to
~/.cache/fso-harness/docs/<binary hash>-<mods hash>/ through a temp folder renamed into place,
with a manifest of the file sizes. A cache counts only if every size matches its manifest.

Why per build: the sexp list and Lua API change between builds; documentation for another build
gives an agent wrong function names. Mods matter too: mods can add sexps (Lua-defined operators).
Why the checks (QA SF-8): the old cache trusted any three files that existed, so a file copied
mid-write stayed cached forever.
"""
import argparse
import contextlib
import hashlib
import itertools
import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path

from . import features, launcher, paths, platform, release, shadowdir
from .cli import register
from .errors import EXIT_ENGINE, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from .launcher import LaunchRequest

FILES = ("sexps.html", "scripting.lua", "scripting.json")
MANIFEST = "manifest.json"
_WAIT_SEC = 120.0
# reference_hooks, which runs at every game launch: the folders of one build it opens at most,
# the entries of the cache root it looks at to find them (one folder per build and mod list;
# nothing prunes the cache), the most it reads of a manifest and of scripting.json (about 1.3 MB
# in each reference cached on the machine this was written on), and the "version" of
# scripting.json its reading of "actions" was checked against (doc_json.cpp writes 2 today; a
# file with another number is a format nobody has compared with this reading).
_REFERENCES_READ = 8
_REFERENCE_ENTRIES = 20_000
_MANIFEST_CAP = 64 * 1024
_JSON_CAP = 32 * 1024 * 1024
_ACTIONS_VERSION = 2
_LOCK_WAIT_SEC = 600.0   # longest wait for another caller generating the same key
_FINGERPRINT_MAX = 50_000   # files per api_docs call; bounds the walk of the mods
_SETTLE_SEC = 1.0   # sizes count as stable when two reads this far apart agree
# How each file ends, from the code that writes it (fs2open-3424) and the real files saved in
# docs/research: sexps.html ends with fputs("</body>\n</html>\n") (parse/sexp.cpp output_sexps);
# scripting.lua opens with "-- Lua Stub File" and its last line is the json_encodeexception alias
# (scripting/doc_luastub.cpp:591, :577, then a blank line at :638). scripting.json is one JSON
# object holding "version" and "elements" (scripting/doc_json.cpp output_json_doc). If a future
# build changes these, generation fails loudly naming the file, rather than caching a guess.
_LUA_HEAD = "-- Lua Stub File"
_LUA_LAST = "--- @alias json_encodeexception"
_HTML_END = "</html>"


_SHA_RE = re.compile(rf"^[0-9a-f]{{{features.SHA_DIGITS}}}$")


def _file_hash(path: Path) -> str:
    """Return the name of the build in the file (features.file_sha12: one definition, so the
    name a launch records is the name a reference is filed under, issue #51 QA FR-1)."""
    return features.file_sha12(path)


def _mod_fingerprint(fs2: Path, mods: list[str]) -> list[tuple[str, int, int]]:
    """Return (path, size, mtime_ns) for every file that can change the generated reference.

    Covered: each mod's data/tables and data/scripts (Lua-defined sexps and scripts live there)
    and the .vp and .vpc archives at its top. Names, sizes and mtimes only, never file
    contents: hashing MediaVPs would read gigabytes on every call. Limits: an edit that keeps
    both size and mtime goes unnoticed; files elsewhere in a mod (or .vp files in subfolders)
    are not looked at; FS2PATH's own loose files only count through FS2PATH's path in the key.
    """
    out: list[tuple[str, int, int]] = []
    seen = 0
    # Per comma-separated part, as the engine reads -mod (QA 2026-12-08 CR-7/AT-10): an entry
    # "A,B" fingerprinted as one folder named "A,B" covered neither mod's tables.
    for mod in [m for m in ",".join(mods).split(",") if m]:
        root = fs2 / mod
        top = root.iterdir() if root.is_dir() else iter(())
        loose = [root / d for name in ("data/tables", "data/scripts")
                 for d in paths.matching_folders(str(root), name)]
        walk = itertools.chain(*(d.rglob("*") for d in loose),
                               (p for p in top if paths.is_archive(p.name)))
        for p in walk:   # lazy walk, so the cap stops it rather than counting after the fact
            seen += 1
            if seen > _FINGERPRINT_MAX:
                raise HarnessError(EXIT_USAGE, f"more than {_FINGERPRINT_MAX} table/script "
                                   "entries in the mods", "pass fewer mods to api_docs")
            if p.is_file():
                st = p.stat()
                out.append((str(p.relative_to(fs2)), st.st_size, st.st_mtime_ns))
    return sorted(out)


def cache_dir(binary: str, mods: list[str], fs2: Path | None = None,
              engine_hash: str | None = None) -> Path:
    """Return the cache folder for this engine binary, FS2PATH, mod list and mod contents.

    WHY all four (cross-family X-5): mods add sexps and Lua API through their tables and scripts,
    so a changed mod under the same name, or another game folder with same-named mods, must not
    be served the old reference. For an unpacked release the engine is hashed, not its AppRun
    script, which can be the same text in two releases (issue #17). `fs2`: a session's own game
    folder (issue #51), else today's FS2PATH. `engine_hash`: the engine's hash as a session's
    launch recorded it (issue #51 QA CR-1), so the lookup is for the engine that runs even when
    the file at the path has been rebuilt since; else the file is hashed now.
    """
    fs2 = fs2 or paths.fs2path()
    key = json.dumps([str(fs2), mods, _mod_fingerprint(fs2, mods)])
    mods_hash = hashlib.sha256(key.encode()).hexdigest()[:8]
    if engine_hash is None:
        engine_hash = _file_hash(Path(release.engine_of(binary)[0] or binary))
    elif not _SHA_RE.fullmatch(engine_hash):  # it becomes a folder name (QA FR-10, FR2-6)
        raise HarnessError(EXIT_USAGE, f"not a build hash: {engine_hash!r}",
                           "the session record's engine_hash is damaged")
    return _cache_root() / f"{engine_hash}-{mods_hash}"


def _cache_root() -> Path:
    """The folder that holds every build's reference, one subfolder per engine and mod list.
    An empty XDG_CACHE_HOME counts as unset (the XDG rule, as platform/linux_dirs.py reads it):
    read as a path it would be the current folder, which can be a checkout under test."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    # a relative value is ignored too (the XDG rule): it would be a folder under the current
    # one, where a checkout under test can hold a made-up reference (QA HW-5)
    home = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return home / "fso-harness" / "docs"


def _json_reason(text: str) -> str | None:
    """Return why scripting.json text is incomplete, or None."""
    try:
        doc = json.loads(text)
    except ValueError:
        return "scripting.json is not valid JSON (cut off?)"
    if not isinstance(doc, dict) or "version" not in doc or "elements" not in doc:
        return "scripting.json lacks its version/elements keys"
    return None


def _lua_reason(text: str) -> str | None:
    """Return why scripting.lua text is incomplete, or None."""
    last = text.rstrip().rsplit("\n", 1)[-1]
    if text.startswith(_LUA_HEAD) and last.startswith(_LUA_LAST):
        return None
    return f"scripting.lua does not start with {_LUA_HEAD!r} and end with {_LUA_LAST!r}"


def incomplete_reason(path: Path) -> str | None:
    """Return why a generated reference file is not complete, or None when it is."""
    text = path.read_bytes().decode("utf-8", errors="replace")
    if not text.strip():
        return f"{path.name} is empty"
    if path.name == "scripting.json":
        return _json_reason(text)
    if path.name == "scripting.lua":
        return _lua_reason(text)
    if text.rstrip().endswith(_HTML_END):
        return None
    return f"{path.name} does not end with {_HTML_END}"


def _wait_written(shadow: Path, sid: str) -> None:
    """Wait (bounded) until all three files exist and their sizes hold still for _SETTLE_SEC."""
    deadline = time.monotonic() + _WAIT_SEC
    last: dict[str, int] | None = None
    while time.monotonic() < deadline:
        found = shadowdir.collect(shadow, list(FILES))
        sizes = {n: p.stat().st_size for n, p in found.items()}
        if len(sizes) == len(FILES) and sizes == last:
            return
        last = sizes if len(sizes) == len(FILES) else None
        time.sleep(_SETTLE_SEC if last else 0.5)
    raise HarnessError(EXIT_ENGINE, "the engine did not finish writing its reference files",
                       f"see `fsoctl log {sid}`", {"id": sid})


def _install(shadow: Path, dest: Path) -> None:
    """Copy the checked files and a size manifest into a temp folder, then rename it to dest.

    WHY the rename: a reader (or a crash) never sees a half-filled cache folder. An old dest is
    moved aside first because a folder cannot be renamed onto a non-empty one.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp-{secrets.token_hex(4)}"
    tmp.mkdir()
    try:
        sizes = {}
        for name, src in shadowdir.collect(shadow, list(FILES)).items():
            shutil.copy2(src, tmp / name)
            sizes[name] = (tmp / name).stat().st_size
        (tmp / MANIFEST).write_text(json.dumps({"files": sizes}, indent=1), encoding="utf-8")
        old = dest.parent / f".{dest.name}.old-{secrets.token_hex(4)}"
        if dest.exists():
            os.rename(dest, old)
        os.rename(tmp, dest)
        shutil.rmtree(old, ignore_errors=True)   # best effort: a leftover is harmless and hidden
    finally:
        # After a successful rename tmp no longer exists; after a failure it must not pile up
        # beside the cache (cross-family Y-10).
        shutil.rmtree(tmp, ignore_errors=True)


def _generate(exe: str, mods: list[str], dest: Path) -> None:
    """Run the engine with the doc flags in a shadow folder, quit it, check and cache the files."""
    shadow = shadowdir.make(paths.fs2path(),
                            paths.runtime_root() / "shadows" / secrets.token_hex(4))
    req = LaunchRequest(binary=exe, mods=mods, skip_movies=True, cwd=str(shadow),
                        extra_args=["-output_sexps", "-output_script_lua", "-output_script_json"])
    sid = launcher.launch(req)["id"]
    try:
        # The name the reference is filed under came from the file before this launch; the
        # engine that writes it is the one this launch scanned, and on Linux the running image
        # is checked against that scan. A rebuild landing between the two would file one build's
        # API under another's name (issue #51 QA FR-4, FR2-4, XFA-3): refused, as is a launch
        # whose build cannot be named. Where the running image cannot be compared (Windows, a
        # wrapper, a packed AppImage), a file that still carries the launch's stamp after the
        # engine started shows nothing replaced it in between; one that changed is refused,
        # even if the change came after the start (the safe side, QA FR3-1).
        gen = launcher.session.load(sid)
        ran = gen.switches.get("engine_hash")
        if ran is None:
            raise HarnessError(EXIT_ENGINE, "the launch could not hash the engine file, so its "
                               "reference cannot be named", "check that the file is readable")
        runs = launcher.runs_launched_file(gen)
        if platform.PROC_EXE and gen.engine != gen.binary and runs is not True:
            # A script names the engine (an AppRun), and the scan and the reference's name are
            # of that named file. Where the running image can be read, "it is another file"
            # must not pass as "cannot be compared": a script that started a different engine
            # would file that engine's hooks under the named one's hash, and every launch of
            # the named engine reads them from there (QA HW-1).
            raise HarnessError(EXIT_ENGINE, "the engine that ran is not the engine the "
                               "launched script names, so its API reference cannot be filed "
                               "under that engine's name",
                               "give the engine file itself as the binary")
        if (not dest.name.startswith(f"{ran}-") or runs is False
                or (runs is None and launcher.engine_file_changed(gen))):
            raise HarnessError(EXIT_ENGINE, "the engine file changed while its API reference "
                               "was being made", "run api_docs again once the build is done")
        _wait_written(shadow, sid)
        launcher.quit(sid)   # a clean exit: every file the engine had open is closed
    finally:
        launcher.stop(sid)   # idempotent; also covers a failed wait or quit
    for name, path in shadowdir.collect(shadow, list(FILES)).items():
        reason = incomplete_reason(path)
        if reason:
            raise HarnessError(EXIT_ENGINE, f"reference file incomplete: {reason}",
                               f"run api_docs --refresh; if it repeats see `fsoctl log {sid}` "
                               f"(a new build may end {name} differently)", {"id": sid})
    _install(shadow, dest)


def _key_lock_path(dest: Path) -> Path:
    """Return the lock file that serialises generating and publishing one cache key."""
    return dest.parent / f".{dest.name}.lock"


@contextlib.contextmanager
def _key_lock(dest: Path):
    """Hold the cache key's lock while generating and publishing (bounded wait).

    WHY: two api_docs calls for one key both saw no cache, both generated, and the second
    rename failed against the first's folder, leaving its temp folder behind (cross-family Y-10).
    The wait covers one whole generation (engine start, writing, quit) by another caller.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    # "a": never truncates the lock file
    with open(_key_lock_path(dest), "a", encoding="utf-8") as f:
        deadline = time.monotonic() + _LOCK_WAIT_SEC
        while not platform.locks.lock_exclusive(f):   # bounded by the deadline below
            if time.monotonic() > deadline:
                raise HarnessError(EXIT_TIMEOUT, f"another api_docs held {dest.name} for "
                                   f"{_LOCK_WAIT_SEC:.0f}s", "retry later") from None
            time.sleep(0.2)
        yield   # released when the file closes


def _cache_valid(dest: Path) -> bool:
    """True when dest holds every file at exactly the size its manifest recorded."""
    try:
        manifest = _read_capped(dest / MANIFEST, _MANIFEST_CAP)
        if manifest is None:
            return False
        sizes = json.loads(manifest)["files"]
        return all((dest / n).stat().st_size == sizes[n] for n in FILES)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def _read_capped(path: Path, cap: int) -> bytes | None:
    """Return the bytes of the regular file at `path` if it holds at most `cap` of them, else
    None (also for a folder, a FIFO, a device, and anything that cannot be read). A FIFO or
    device is not waited on, and where the system has the flag (Linux and macOS; not Windows)
    a link as the last part of the path is not followed. Nothing past the cap is read: this
    runs at every game launch, and a cache folder that went wrong must not hang or fill one."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        regular = stat.S_ISREG(info.st_mode) and info.st_size <= cap
    except OSError:
        regular = False
    if not regular:
        # closed by hand: a folder opens read-only without error on Linux, and wrapping its
        # descriptor in a file object raises (QA HF-2)
        os.close(fd)
        return None
    with open(fd, "rb") as f:
        try:
            data = f.read(cap + 1)
        except OSError:
            return None
    return data if len(data) <= cap else None


def _reference_folders(engine_hash: str) -> tuple[list[Path], bool]:
    """Return (the reference folders of the build with this hash, newest first and at most
    _REFERENCES_READ; whether the listing was cut short). A folder counts when it is a real
    folder named <hash>-<mod list hash> (a link is not one where the system can tell); the
    listing looks at no more than _REFERENCE_ENTRIES entries of the cache root and says so when
    there were more. Newest first, so a reference api_docs has just made is the one read
    whatever older folders hold. An entry that goes away while it is looked at (api_docs
    --refresh moves a folder aside) costs only itself."""
    root = _cache_root()
    found, cut = [], False
    with os.scandir(root) as entries:
        for n, entry in enumerate(entries):
            if n >= _REFERENCE_ENTRIES:
                cut = True
                break
            try:
                if entry.name.startswith(engine_hash + "-") and entry.is_dir(
                        follow_symlinks=False):
                    found.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
            except OSError:
                continue
    return [root / name for _, name in sorted(found, reverse=True)[:_REFERENCES_READ]], cut


def _actions_of(dest: Path) -> set[str] | None:
    """Return the hook names in the reference at `dest`, or None when it cannot be taken as the
    engine's whole list: scripting.json must be a regular file of the size its manifest
    recorded (a generation that was cut off left no manifest), in the format this reading was
    checked against (_ACTIONS_VERSION), and every action must carry a name (one without means
    the list is not whole, and a list that is not whole must not stand for the engine's)."""
    manifest = _read_capped(dest / MANIFEST, _MANIFEST_CAP)
    body = _read_capped(dest / "scripting.json", _JSON_CAP)
    if manifest is None or body is None:
        return None
    try:
        if json.loads(manifest)["files"]["scripting.json"] != len(body):
            return None
        doc = json.loads(body)
        if doc["version"] != _ACTIONS_VERSION:
            return None
        names = {a["name"] for a in doc["actions"]}
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return names if names and all(isinstance(n, str) and n for n in names) else None


def _is_hash(engine_hash) -> bool:
    """True when `engine_hash` has the shape of a build's hash: it becomes part of a folder name."""
    return isinstance(engine_hash, str) and _SHA_RE.fullmatch(engine_hash) is not None


def reference_for(engine_hash: str | None) -> tuple[set[str] | None, str | None]:
    """Return (the name of every hook the engine with this hash registers, None), from a
    reference that api_docs made for it (scripting.json's "actions": the engine writes that
    list from the same registry engine.addHook looks a name up in, scripting.cpp); or (None,
    why) when the cache gave no list: "unusable" (a folder of this build is cached and none
    could be used: damaged, or a format this reading was not checked against), "cut" (the
    cache folder holds more entries than are looked at, so one may be there), None (none is
    cached). One look at the cache answers both, so the two cannot disagree while api_docs
    publishes (QA HW-4). Never generates a reference: that starts the engine, outside any
    sandbox. Never raises: it runs at every game launch.

    WHY: the launch tells the bridge which optional hooks to subscribe to, and a scan of the
    binary for the names misses one that an optimized build does not store as one string
    (probe-results section 31). Any mod list's reference will do: every hook is a constant of
    the engine's own code, registered before main() runs (hook_api.cpp: HookBase's constructor
    adds itself to the registry), so no mod's table can add or remove one. A deprecated hook is
    still on the list, as its name is still in the binary for the scan (none of the bridge's
    is deprecated). WHY the reason: the launch's warning must not send an agent to api_docs
    when api_docs would answer "cached" (QA HF-4). The caller must pass the hash of an ENGINE
    file: any file has a hash, and one filed under a script's says nothing of the engine the
    script starts (launcher._hooks_for).
    """
    if not _is_hash(engine_hash):
        return None, None
    try:
        folders, cut = _reference_folders(engine_hash)
        for dest in folders:
            names = _actions_of(dest)
            if names:
                return names, None
    except (OSError, RuntimeError):    # no cache yet, not listable, or no home to look under
        return None, None
    return None, "unusable" if folders else ("cut" if cut else None)


def reference_hooks(engine_hash: str | None) -> set[str] | None:
    """reference_for()'s list alone: the hook names, or None when the cache gave none."""
    return reference_for(engine_hash)[0]


def cached_reference(binary: str, mods: list[str], fs2: Path | None = None,
                     engine_hash: str | None = None) -> Path | None:
    """Return this build's reference folder if a complete cache already exists, else None.

    Never generates (that launches the engine); the `lua` verb's pre-send check uses this and
    reports itself skipped when it returns None.
    """
    dest = cache_dir(binary, mods, fs2, engine_hash)
    return dest if _cache_valid(dest) else None


def api_docs(binary: str | None = None, mods: list[str] | None = None,
             refresh: bool = False) -> dict:
    """Return {"dir", "files", "cached"} for this build's reference, generating it if needed."""
    exe = binary or os.environ.get("FSO_BIN")
    if not exe:
        raise HarnessError(EXIT_USAGE, "no engine binary", "pass --binary or export FSO_BIN")
    mods = mods or []
    mods = paths.find_mods(mods)      # before the cache lock and shadow folder (QA XFG-3)
    dest = cache_dir(exe, mods)
    cached = not refresh and _cache_valid(dest)
    if not cached:
        with _key_lock(dest):
            # Recheck under the lock: another fsoctl may have just generated this key while we
            # waited for it, and running the engine again would only race its publication.
            cached = not refresh and _cache_valid(dest)
            if not cached:
                _generate(exe, mods, dest)
    return {"dir": str(dest), "files": {n: str(dest / n) for n in FILES}, "cached": cached}


def _cfg(p: argparse.ArgumentParser) -> None:
    """Add the `api_docs` verb's arguments."""
    p.add_argument("--binary")
    p.add_argument("--mods", default="")
    p.add_argument("--refresh", action="store_true", help="regenerate even if cached")


@register("api_docs", "sexp and Lua API reference generated by this exact build", _cfg)
def _cli(args: argparse.Namespace) -> dict:
    """CLI wrapper for api_docs()."""
    return api_docs(args.binary, [m for m in args.mods.split(",") if m], args.refresh)
