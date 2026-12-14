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

    $FSO_HARNESS_SANDBOX_ROOT (tests) else $XDG_CACHE_HOME/fso-harness/sandbox-runs else
    ~/.cache/fso-harness/sandbox-runs. WHY on disk and not in the runtime root (QA 2026-11-13
    AT2-1/SA2-1): the runtime root is the user's /run/user tmpfs (a few GB free); an untrusted
    engine filling its prefs there fills the folder the desktop's sockets live in, and the
    scope's memory limit is larger than that tmpfs. On disk the per-file limit and the runner's
    size watchdog (runner._Watchdog) stop it first.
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


def real_folder(root: str, name: str) -> str:
    """Return folder `name` ("/" between its parts) below `root`, spelled as it is on the disk, the
    way the engine looks for it: exactly, then folder by folder without regard to upper and lower
    case (cmdline.cpp, handle_unix_modlist; cfilesystem.cpp for data/tables and the like). What is
    not found stays as it was given. Refuses (EXIT_USAGE) a name that fits several folders: the
    engine takes the first one the disk lists, which cannot be told from here."""
    there = os.path.isdir(os.path.join(root, name))
    at, parts = root, name.split("/")
    for n, part in enumerate(parts):
        try:
            found = sorted(d for d in os.listdir(at) if fold(d) == fold(part)
                           and os.path.isdir(os.path.join(at, d)))
        except OSError:
            found = []
        if there and part in found:          # exactly; on Windows `there` is true in any case
            found = [part]
        if len(found) > 1:
            raise HarnessError(EXIT_USAGE, f"{name!r} fits several folders in {shown(at)} that "
                               "differ in upper and lower case only: "
                               f"{', '.join(shown(d) for d in found)}",
                               "write the name exactly as its folder is")
        if not found:
            break
        parts[n], at = found[0], os.path.join(at, found[0])
    return "/".join(parts)


def _loads(entries: list[str]) -> bool:
    """Whether a folder with these entries holds anything the engine reads from a mod."""
    return any(fold(e) == b"data" or fold(e).endswith((b".vp", b".vpc")) for e in entries)


def _check_mod_folder(given: str, path: str) -> None:
    """Refuse (EXIT_USAGE) mod `given`, looked for at `path`, when the engine would load nothing
    of it and say nothing: no such folder, one that cannot be listed, or a package whose mods are
    one level down (tvwp-1.0.1/tvwp_core). A folder that holds nothing at all passes: there is
    nothing to miss in it."""
    if not os.path.isdir(path):
        gone = os.path.lexists(path) and not os.path.exists(path)      # a link to nowhere
        raise HarnessError(EXIT_USAGE, f"mod {given!r} is not a folder in FS2PATH"
                           + (f" (it leads to {shown(os.path.realpath(path))}, which is not "
                              "there)" if gone else ""),
                           "its disk may not be mounted; ask the user before changing the link"
                           if gone else
                           "check the spelling; --mods takes folder names inside FS2PATH, a "
                           "package subfolder written with / (e.g. trollferno-1.0.0/trollferno)")
    try:
        entries = sorted(os.listdir(path))
        inner = [] if _loads(entries) else \
            [d for d in entries if os.path.isdir(os.path.join(path, d))
             and _loads(os.listdir(os.path.join(path, d)))]
    except OSError as e:
        raise HarnessError(EXIT_USAGE, f"mod {given!r} cannot be read: {e.strerror}",
                           "check the folder's permissions") from None
    if inner:
        raise HarnessError(EXIT_USAGE, f"mod {given!r} holds no data of its own: its mods are in "
                           f"{len(inner)} of its subfolders",
                           "name the ones you need, as "
                           + ", ".join(shown(f"{given}/{d}") for d in inner[:20]))


def find_mods(mods: list[str]) -> list[str]:
    """Return a --mods list as one entry for each mod, each spelled as its folder in FS2PATH is.

    Receives the list as the verb got it (an entry may hold commas, which the engine splits on).
    Refuses (EXIT_USAGE) a name check_mod_part refuses, an empty one included, then one the engine
    would load nothing of (_check_mod_folder): it skips such a mod without a word, and the session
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
    found = [real_folder(game, part) for part in parts]
    for given, name in zip(parts, found, strict=True):
        _check_mod_folder(given, os.path.join(game, name))
    return found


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
