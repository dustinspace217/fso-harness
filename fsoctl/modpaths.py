"""Where a --mods entry's folder is, and what the engine is told to load.

WHY this module: FSO joins its working folder and each -mod part exactly as written
(cfilesystem.cpp, cf_add_mod_roots: root + separator + part, with / and \\ turned into the
system's separator). So a mod is "a folder path relative to the working folder", and the
harness must decide which paths a caller may name. Until 2026-12-08 the rule was "a plain
folder name directly in FS2PATH" (QA SA2-2: "../x" pointed the engine anywhere). Two real
layouts did not fit it (reported by a mod developer on a Knossos library):

- a Nebula/Knossos package keeps its data one level down, FS2/<mod>-<version>/<package>/data,
  so the caller must be able to name a SUBFOLDER: "trollferno-1.0.0/trollferno";
- some mods live outside FS2PATH altogether (Knossos keeps engine-fork packages such as
  Open FreeSpace's in its library's bin folder), so the user may list EXTRA MOD FOLDERS in
  $FSO_HARNESS_MOD_PATHS, and the harness looks a mod up there when FS2PATH lacks it.

The caller still never writes "..": a part is checked component by component (check_part),
and only the harness itself builds the "../" path that reaches an extra folder
(engine_parts), after it has found the mod there. With the variable unset and plain names,
the engine is given exactly what it was given before.

Every place that turns a mod name into a folder goes through locate(): the engine's command
line (launcher.build_argv), qtFRED's mission lookup, the sandbox's read-only binds, validate's
existence check, api_docs' cache fingerprint and the mission finder (fred.find_mission).
"""
import os
from pathlib import Path

from . import platform
from .errors import EXIT_USAGE, HarnessError

MOD_PATHS_ENV = "FSO_HARNESS_MOD_PATHS"


def check_part(part: str) -> None:
    """Refuse (EXIT_USAGE) one comma-separated -mod part that is not a safe relative folder path.

    Receives one part as the caller wrote it. Returns nothing; raises HarnessError.
    A part is one or more folder names joined by "/". Each name is refused when it is empty
    (so a leading "/" or a "//" fails), is made only of dots and spaces ("..", ".", "... "),
    or holds "\\", ":" or NUL. The reasons, kept from the plain-name rule this replaces:
    ".." would leave FS2PATH (QA SA2-2); on Windows "\\" is a separator and "C:" a drive, so
    "..\\x" or "C:x" pointed the engine elsewhere while a "/"-only check let them pass (QA
    Plan B SA-2); Windows is said to drop trailing dots and spaces from a name, which could
    turn ".. " into "..". Only "/" separates folders here: the engine turns it into "\\" on
    Windows itself, so one spelling works on both systems.
    """
    for name in part.split("/"):
        if not name.rstrip(". ") or any(c in name for c in "\\:\0"):
            raise HarnessError(EXIT_USAGE, f"mod name {part!r} is not a folder path inside a "
                               "mod folder",
                               "name a mod folder in FS2PATH (e.g. MVPS-4.7.3), or a folder "
                               "inside one with / (e.g. trollferno-1.0.0/trollferno); no "
                               f"'..', '\\', ':' or leading '/'. Mods kept elsewhere: list "
                               f"their parent folders in {MOD_PATHS_ENV}")


def parts(mods: list[str]) -> list[str]:
    """Split a --mods list into its parts. Each list entry may itself hold several
    comma-separated names, because the engine splits -mod on commas (QA SA-5). Empty parts
    are dropped; launch refuses them earlier, the read-only callers just skip them."""
    return [p for entry in mods for p in entry.split(",") if p]


def extra_roots() -> list[str]:
    """Return the extra mod folders from $FSO_HARNESS_MOD_PATHS, in the order given.

    The value is a list separated like PATH (":" on Linux, ";" on Windows; os.pathsep).
    Unset or empty means none, which is every install that predates the variable. Each
    entry must be an absolute path to an existing folder; anything else is refused
    (EXIT_USAGE) rather than skipped, because a skipped entry would surface later as a
    mod the engine silently did not load. Returned as absolute path strings, because the
    list is stored in the session record (session.Session.mod_paths) as JSON.
    """
    value = os.environ.get(MOD_PATHS_ENV, "")
    out: list[str] = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue                  # "a::b" or a trailing separator: nothing to look up
        if not Path(entry).is_absolute() or not Path(entry).is_dir():
            raise HarnessError(EXIT_USAGE, f"{MOD_PATHS_ENV} entry {entry!r} is not an "
                               "absolute path to an existing folder",
                               f"set {MOD_PATHS_ENV} to absolute folder paths separated by "
                               f"{os.pathsep!r}, or unset it")
        out.append(str(Path(entry)))
    return out


def locate(fs2path: str, roots: list[str], part: str) -> Path:
    """Return the folder one mod part names: under FS2PATH, else under an extra root.

    Receives the game folder, the extra roots (extra_roots(), or a session's mod_paths) and one
    part already passed by check_part. The part's FIRST folder decides where it lives:
    FS2PATH wins whenever it has an entry of that name (os.path.lexists, so a dangling link
    still counts as FS2PATH's, as it did before extra roots existed); otherwise the first
    extra root holding that folder; otherwise FS2PATH again, so a misspelled mod is reported
    against FS2PATH exactly as before. Pure lookup: creates and changes nothing.
    """
    top = part.split("/", 1)[0]
    if os.path.lexists(Path(fs2path) / top):
        return Path(fs2path) / part
    for root in roots:
        if (Path(root) / top).is_dir():
            return Path(root) / part
    return Path(fs2path) / part


def _relative(target: Path, cwd: str) -> str:
    """Return the path from the engine's working folder to `target` (a mod in an extra root).

    WHY two ways: the engine opens "<cwd>/<part>" and the OS walks each ".." in it. Linux
    walks ".." through the folder's REAL parent (a symlinked working folder's ".." is the
    link target's parent), and the engine's cwd is the real path (getcwd), so both ends are
    resolved first. Windows removes ".." from the text before it looks at the disk, and the
    cwd is the path as it was set, so both ends stay as written there (platform.DOTDOT_LEXICAL;
    Windows' documented behaviour, not yet measured in the VM). Different drives on Windows
    have no relative path: refused, naming the folders.

    The engine also joins each -mod part to its user folder (the session's prefs,
    cf_add_mod_roots with Cfile_user_dir). There this path is counted from the prefs folder,
    not the working folder, so it normally names no folder and the engine skips that root, as
    it does for any mod a prefs folder lacks (in the run below it named /run/tmp/..., absent).
    Open question for review: a layout where it does name a real folder.
    Measured on Linux 2026-12-08: a launch with an extra-folder mod and a package subfolder
    loaded files from both (cf.fileExists true for each, false for a missing name).
    """
    if platform.DOTDOT_LEXICAL:
        start, dest = os.path.abspath(cwd), os.path.abspath(target)
    else:
        start, dest = os.path.realpath(cwd), os.path.realpath(target)
    try:
        return os.path.relpath(dest, start)
    except ValueError:
        raise HarnessError(EXIT_USAGE, f"mod folder {dest} is on another drive than the "
                           f"engine's working folder {start}",
                           f"keep the {MOD_PATHS_ENV} folders on the drive that holds FS2PATH "
                           "and the harness's runtime folder") from None


def engine_parts(fs2path: str, roots: list[str], cwd: str, mods: list[str]) -> list[str]:
    """Return the -mod parts to give the engine, in the caller's order.

    Receives the session's game folder, its stored extra roots, the engine's working folder
    (FS2PATH or a shadow folder, whose links mirror FS2PATH's folders) and the --mods list.
    A part found in FS2PATH is passed exactly as written; a part found in an extra root is
    passed as the relative path from the working folder to it (_relative).
    """
    out = []
    for part in parts(mods):
        where = locate(fs2path, roots, part)
        out.append(part if where == Path(fs2path) / part else _relative(where, cwd))
    return out
