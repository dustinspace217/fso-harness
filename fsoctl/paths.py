"""Where the harness keeps things.

Runtime root: $FSO_HARNESS_RUNTIME (tests) else the OS's default (platform.dirs: on Linux
$XDG_RUNTIME_DIR/fso-harness), mode 0700 so other users cannot read session channels. Session
ids are validated so a caller-supplied id can never escape the root.
"""
import os
import re
from pathlib import Path

from . import platform
from .errors import EXIT_NOT_FOUND, EXIT_USAGE, HarnessError

BRIDGE_MOD = "fso_harness_bridge"
_SID_RE = re.compile(r"^s[0-9a-f]{8}$")


def runtime_root_path() -> Path:
    """Return where the runtime root is, or would be made: $FSO_HARNESS_RUNTIME, else the
    platform's own place. Creates nothing (a launch can be refused over this path before
    any folder exists)."""
    override = os.environ.get("FSO_HARNESS_RUNTIME")
    return Path(override) if override else platform.dirs.runtime_root()


def runtime_root() -> Path:
    """Return the private runtime root, creating it with mode 0700."""
    root = runtime_root_path()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def state_dir() -> Path:
    """Return the harness's persistent state folder (mode 0700), creating it.

    $FSO_HARNESS_STATE (tests) else $XDG_STATE_HOME/fso-harness else ~/.local/state/fso-harness.
    WHY not the runtime root: that is tmpfs, emptied at logout and by `fsoctl cleanup`; the audit
    log must outlive both (QA SA-8).
    """
    override = os.environ.get("FSO_HARNESS_STATE")
    root = Path(override) if override else platform.dirs.state_root()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def sandbox_root() -> Path:
    """Return the folder (mode 0700, created) holding sandbox sessions' prefs folders on disk.

    $FSO_HARNESS_SANDBOX_ROOT (a disk with more room; tests) else
    $XDG_CACHE_HOME/fso-harness/sandbox-runs else ~/.cache/fso-harness/sandbox-runs. WHY on disk
    and not in the runtime root (QA 2026-11-13 AT2-1/SA2-1): the runtime root is the user's
    /run/user tmpfs (a few GB free); an untrusted engine filling its prefs there fills the folder
    the desktop's sockets live in, and the scope's memory limit is larger than that tmpfs. On disk
    the per-file limit and the runner's size watchdog (runner._Watchdog) stop it first.
    """
    override = os.environ.get("FSO_HARNESS_SANDBOX_ROOT")
    root = Path(override) if override else platform.dirs.sandbox_root()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def is_session_id(name: str) -> bool:
    """True if `name` has the shape of a session id ("s" and 8 hex digits)."""
    return bool(_SID_RE.match(name))


def session_dir(sid: str) -> Path:
    """Return the run folder for session `sid` (validated id; the folder may not exist yet)."""
    if not _SID_RE.match(sid):
        raise HarnessError(EXIT_NOT_FOUND, f"not a session id: {sid!r}", "use `fsoctl list`")
    return runtime_root() / sid


_MID_RE = re.compile(r"^m[0-9a-f]{8}$")


def matches_root() -> Path:
    """Return the folder that holds one subfolder per match (created, under the runtime root)."""
    root = runtime_root() / "matches"
    root.mkdir(exist_ok=True)
    return root


def match_dir(mid: str) -> Path:
    """Return the folder for match `mid` (validated id; the folder may not exist yet)."""
    if not _MID_RE.match(mid):
        raise HarnessError(EXIT_NOT_FOUND, f"not a match id: {mid!r}", "use `fsoctl match list`")
    return matches_root() / mid


def fs2path() -> Path:
    """Return the FreeSpace 2 game directory from $FS2PATH (must exist)."""
    value = os.environ.get("FS2PATH")
    if not value or not Path(value).is_dir():
        raise HarnessError(EXIT_USAGE, "FS2PATH is not set to a game directory",
                           "export FS2PATH=/path/to/FS2 (the folder with root_fs2.vp)")
    return Path(value)


def check_mod_part(part: str) -> None:
    """Refuse (EXIT_USAGE) one comma-separated --mods part that is not a folder path inside FS2PATH.

    Receives one part as the caller wrote it; returns nothing, raises HarnessError.
    WHY a path and not only a name (2026-12-08): a Knossos/Nebula package keeps its data one
    level down (FS2/trollferno-1.0.0/trollferno/data), so the caller must be able to name
    "trollferno-1.0.0/trollferno". The engine joins its working folder and each -mod part as
    written, turning "/" into the system's separator (cfilesystem.cpp, cf_add_mod_roots), so
    the subfolder works on both systems when written with "/".
    Each "/"-separated folder is refused when it is empty (so a leading "/" or "//" fails), is
    made only of dots and spaces ("..", "." , "... "), or holds "\\", ":", "," or NUL. The
    reasons, from the plain-name rule this extends: ".." would leave FS2PATH (QA SA2-2); on
    Windows "\\" is a separator and "C:" a drive, so "..\\x" or "C:x" left FS2PATH while a
    "/"-only check let them pass (QA Plan B SA-2); Windows is said to drop trailing dots and
    spaces from a name, which could turn ".. " into "..". A comma: the engine splits -mod on
    it, so "MVPS,.." given here unsplit would smuggle ".." past the check (cross-family XFG-4;
    find_mods splits first, so this only guards a caller that forgets to).
    """
    for name in part.split("/"):
        if not name.rstrip(". ") or any(c in name for c in "\\:,\0"):
            raise HarnessError(EXIT_USAGE, f"mod name {part!r} is not a folder path inside "
                               "FS2PATH",
                               "name a mod folder in FS2PATH (e.g. MVPS-4.7.3), or a folder "
                               "inside one with / (e.g. trollferno-1.0.0/trollferno); no "
                               "'..', '\\', ':', '//', or leading or trailing '/'")


def fold(name: str) -> bytes:
    """Return a file name for comparing without regard to case the way the engine does: A to Z only
    (its stricmp is strcasecmp in the C locale)."""
    return os.fsencode(name).lower()           # bytes.lower() changes ASCII letters only


def shown(path: str) -> str:
    """Return a path for a message: quoted, control characters escaped, cut. A link's target is text
    that came with a mod archive, and the reader is usually an agent (QA WP-3)."""
    return repr(path if len(path) <= 200 else path[:200] + "...")


def matching_folders(root: str, name: str) -> list[str]:
    """Return every folder below `root` that `name` ("/" between its parts) fits when upper and
    lower case do not count, spelled as on the disk and sorted. The engine looks for mods
    (cmdline.cpp, handle_unix_modlist) and for data/tables and the like (cfilesystem.cpp,
    cf_init_root_pathtypes) that way. A folder that cannot be listed holds none."""
    found = [""]
    for part in name.split("/"):
        inside = []
        for at in found:
            try:
                inside += [f"{at}/{d}".lstrip("/") for d in os.listdir(os.path.join(root, at))
                           if fold(d) == fold(part)]
            except OSError:
                continue
        found = [d for d in inside if os.path.isdir(os.path.join(root, d))]
    return sorted(found)


def is_archive(name: str) -> bool:
    """Whether the engine reads a mod file of this name as an archive (cf_build_pack_list)."""
    return fold(name).endswith((b".vp", b".vpc"))


def _loads(folder: str) -> bool:
    """Whether the engine loads anything of a mod folder: a `data` folder, or an archive or a movie
    or sound file at its top (cfile.cpp, CF_TYPE_ROOT). A link that leads nowhere is none."""
    try:
        return any(os.path.isdir(os.path.join(folder, d)) if fold(d) == b"data" else
                   (is_archive(d) or fold(d).endswith((b".mve", b".ogg")))
                   and os.path.isfile(os.path.join(folder, d))
                   for d in os.listdir(folder))
    except OSError:
        return False


def _not_a_folder(given: str, game: str) -> HarnessError:
    """Return the refusal of mod `given`, which is no folder in `game`: the name is wrong, or a link
    on the way to it leads nowhere."""
    parts = given.split("/")
    ways = [os.path.join(game, *parts[:n + 1]) for n in range(len(parts))]
    dead = next((w for w in ways if os.path.lexists(w) and not os.path.exists(w)), None)
    if dead:
        return HarnessError(EXIT_USAGE, f"mod {given!r} is not a folder in FS2PATH (it leads to "
                            f"{shown(os.path.realpath(dead))}, which is not there)",
                            "its disk may not be mounted; ask the user before changing the link")
    return HarnessError(EXIT_USAGE, f"mod {given!r} is not a folder in FS2PATH",
                        "check the spelling; --mods takes folder names inside FS2PATH, a package "
                        "subfolder written with / (e.g. trollferno-1.0.0/trollferno)")


def _find_mod(given: str, game: str) -> str:
    """Return mod `given` spelled as its folder in `game` (FS2PATH) is. Refuses (EXIT_USAGE) one the
    engine would load nothing of, and a name that fits several folders: the engine takes the
    first one the disk lists, which cannot be told from here."""
    found = matching_folders(game, given)
    if given not in found and len(found) > 1:
        raise HarnessError(EXIT_USAGE, f"mod {given!r} fits several folders that differ in upper "
                           f"and lower case only: {', '.join(shown(d) for d in found)}",
                           "write the name exactly as its folder is")
    name = given if given in found or not found else found[0]
    path = os.path.join(game, name)
    if not os.path.isdir(path):
        raise _not_a_folder(given, game)
    if _loads(path):
        return name
    try:
        inner = [f"{name}/{d}" for d in sorted(os.listdir(path)) if _loads(os.path.join(path, d))]
    except OSError as e:
        raise HarnessError(EXIT_USAGE, f"mod {given!r} cannot be read: {e.strerror}",
                           "check the folder's permissions") from None
    raise HarnessError(EXIT_USAGE, f"mod {given!r} holds nothing the engine loads: no data folder "
                       "and no .vp or .vpc archive that is really there",
                       f"{len(inner)} of its subfolders are mods; name the ones you need, as "
                       f"{', '.join(shown(d) for d in inner[:20])}" if inner else
                       "if one is a link, its disk may not be mounted; the mod may also be "
                       "further down, or the package not unpacked")


def find_mods(mods: list[str]) -> list[str]:
    """Return a --mods list as one entry for each mod, each spelled as its folder in FS2PATH is.

    Receives the list as the verb got it (an entry may hold commas, which the engine splits on).
    Refuses (EXIT_USAGE) a name check_mod_part refuses, an empty one included, then one the engine
    would load nothing of (_find_mod): it skips such a mod without a word, and the session
    is about another mod list than the one asked for (issue #54, QA SF-7).
    Every launch calls this (launcher._check_folders), so a session's record holds the real
    names; so do the verbs that read mod folders before they launch (api_docs, fred_open).
    """
    # Per comma-separated part (QA SA-5/CR-5): an entry "X,.." passed a whole-string check while
    # naming FS2PATH's parent.
    parts = [part for entry in mods for part in entry.split(",")]
    for part in parts:
        check_mod_part(part)
    if not parts:
        return []
    game = str(fs2path())
    return [_find_mod(part, game) for part in parts]


def bridge_source() -> Path:
    """Return the bridge mod folder shipped inside the package."""
    return Path(__file__).resolve().parent / "bridge" / BRIDGE_MOD


def channel_dir(prefs: Path) -> Path:
    """Return the command channel folder for a session whose FSO_PREFERENCES_PATH is `prefs`.

    The engine resolves cf path "data/cache" to <prefs>/<first mod>/data/cache (probed 2026-10-12),
    and the bridge is always first in -mod.
    """
    return prefs / BRIDGE_MOD / "data" / "cache"


# The same folder relative to the session's prefs folder (session.prefs_dir), for safefs, which
# reaches every engine-written file from the prefs folder down (QA 2026-11-13 SA-1).
CHANNEL_REL = f"{BRIDGE_MOD}/data/cache"
