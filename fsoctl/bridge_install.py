"""Install the bridge mod into the game directory, refreshing it when the harness version changes.

WHY a content hash: an older bridge left in FS2PATH would otherwise run silently with a newer
harness (Review Focus 5). The hash covers the INSTALLED tree's contents, not just its stamp file,
so an installed copy edited in place is caught too (QA MU-1 / SL-3).

The installed folder is shared by every session (the engine finds the bridge as the mod folder
FS2PATH/fso_harness_bridge, first in -mod), so a refresh is a takeover of shared state (QA SL-3):
- it runs under a lock keyed by the game folder (state_dir()/locks/bridge-<hash of FS2PATH>.lock),
  so two launches never copy over each other, whatever runtime root each one uses; nothing extra
  is written into FS2PATH for it (fix-wave-2 ruling R1);
- it is refused while ANY harness scope is running (systemd's list, not one runtime root's
  sessions): replacing the folder under a starting engine can hand it a half-old, half-new
  bridge. Scopes are not tagged with their game folder, so a session on another FS2PATH also
  blocks it; that conservative refusal is accepted (R1) and the hint says so;
- on Windows that list holds only the sessions of one runtime root and login, so each session also
  keeps a file of the folder open while it lives, its runner and its engine both (keep_open):
  Windows does not rename a folder with an open file in it, whoever asks, and lets go when the
  processes end, however they end (tests/winlive/test_bridge_held_live.py; issue #94). The launch
  itself holds it from the install until then;
- the new copy is built in a temporary folder inside FS2PATH and renamed into place;
- a folder of that name without the harness stamp is never deleted (it is not ours).
WHY not a versioned folder per hash: the fixed folder name is assumed by -mod, channel_dir and the
shadow folders, and old versions would pile up in the user's game folder (QA fix-wave ruling).
"""
import contextlib
import hashlib
import os
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO

from . import paths, platform, session
from .errors import EXIT_REFUSED, HarnessError
from .platform import scope

STAMP = ".harness-version"
# Contract C5: the bridge reads its version from this file at load time (bridge_info "version").
VERSION_FILE = Path("data") / "text" / "fsoharness-version.txt"
# Files that are not part of the bridge's content: placeholders, and the two files install writes.
_NOT_CONTENT = {Path(".gitkeep"), Path(STAMP), VERSION_FILE}
_LOCK_WAIT = 60.0   # seconds to wait for another install; copying the bridge takes well under 1 s


def _tree_hash(root: Path) -> str:
    """Return a short hash over a bridge tree's relative paths and bytes (see _NOT_CONTENT)."""
    h = hashlib.sha256()
    files = sorted(p for p in root.rglob("*") if p.is_file())
    for f in files:
        rel = f.relative_to(root)
        if rel in _NOT_CONTENT or rel.name == ".gitkeep":
            continue
        h.update(rel.as_posix().encode() + b"\0")   # \0: a name can never run into the bytes
        h.update(f.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def _current(target: Path, version: str) -> bool:
    """True if the installed bridge's contents AND its version file match `version`."""
    if not target.is_dir():
        return False
    vfile = target / VERSION_FILE
    try:
        return (vfile.is_file() and vfile.read_text(encoding="utf-8") == version
                and _tree_hash(target) == version)
    except FileNotFoundError:
        return False    # replaced while it was read, by a launch that has another state folder


def _move_away(target: Path, old: Path) -> None:
    """Rename the installed bridge out of the way; refused while a session keeps it open (Windows).
    Tried again for a moment first: a process that has just ended can still have its file open."""
    try:
        session._while_busy(lambda: os.rename(target, old))
    except PermissionError as e:
        if not platform.BUSY_FILES_REFUSE:
            raise                   # Linux: a real fault, not a file in use
        raise HarnessError(EXIT_REFUSED,
                           f"the bridge in {target} is out of date, but a file in it is in use",
                           "usually by a session started with another FSO_HARNESS_RUNTIME or from "
                           "another Windows login, which keeps it open until it ends (stop it from "
                           "there); else by a program with a file or a terminal open in that "
                           "folder. Then launch again") from e


def keep_open(fs2: Path) -> BinaryIO:
    """Open a file of the installed bridge for a session to hold while it lives, and return it.

    The version file, which every installed bridge has or it is not current. Raises EXIT_REFUSED
    when the folder is not the bridge this harness ships (its launch may have ended, and another
    replaced it, before the runner came here). Looked at after the file is open: from then on no
    launch can replace it (a file in it can still be edited).
    """
    target = fs2 / paths.BRIDGE_MOD
    changed = HarnessError(EXIT_REFUSED, f"the bridge in {target} was replaced or removed while "
                           "this session was starting; launch again", "")
    try:
        held = session._while_busy(lambda: open(target / VERSION_FILE, "rb"))  # noqa: SIM115
    except FileNotFoundError:
        raise changed from None
    try:
        if not session._while_busy(lambda: _current(target, _tree_hash(paths.bridge_source()))):
            raise changed
    except BaseException:
        held.close()
        raise
    return held


def _hold_for_launch(fs2: Path, held: contextlib.ExitStack | None) -> None:
    """Keep the bridge open until `held` closes; only where an open file stops a rename."""
    if held is not None and platform.BUSY_FILES_REFUSE:
        held.enter_context(keep_open(fs2))


def _replace(fs2: Path, target: Path, version: str) -> None:
    """Copy the shipped bridge into a temp folder in FS2PATH, stamp it, and rename it into place.

    The old folder (already checked to carry the stamp) is renamed into the temp folder and
    deleted with it, so nothing half-copied is ever at the real path. If the new copy cannot be
    renamed into place, the old one is renamed back first (QA YK-6), so FS2PATH is never left
    without a bridge.
    """
    work = Path(tempfile.mkdtemp(prefix=f".{paths.BRIDGE_MOD}.", dir=fs2))
    try:
        new = work / "new"
        shutil.copytree(paths.bridge_source(), new, ignore=shutil.ignore_patterns(".gitkeep"))
        (new / VERSION_FILE).parent.mkdir(parents=True, exist_ok=True)
        (new / VERSION_FILE).write_text(version, encoding="utf-8")
        (new / STAMP).write_text(version, encoding="utf-8")
        old = work / "old"
        if target.exists():
            _move_away(target, old)
        try:
            session._while_busy(lambda: os.rename(new, target))
        except OSError:
            if old.exists():
                session._while_busy(lambda: os.rename(old, target))
            raise
    finally:
        shutil.rmtree(work)


def _lock_path(fs2: Path) -> Path:
    """Return this game folder's bridge lock: state_dir()/locks/bridge-<16 hex>.lock (0700 dir)."""
    key = hashlib.sha256(os.path.realpath(fs2).encode()).hexdigest()[:16]
    locks = paths.state_dir() / "locks"
    locks.mkdir(mode=0o700, exist_ok=True)
    return locks / f"bridge-{key}.lock"


def install(fs2: Path, held: contextlib.ExitStack | None = None) -> dict:
    """Ensure FS2PATH/fso_harness_bridge matches the shipped bridge; return path/version/updated.

    held: a launch's own (launcher.launch). On Windows it then also keeps the bridge open, from
    inside the lock until the launch ends, by which time the session's runner holds it: no other
    launch can replace it in between.

    Raises EXIT_REFUSED when a refresh is needed but any harness scope is running (launch calls
    this before its own session's scope exists, so every listed scope is another session), when
    a file of the old one is in use (Windows; _move_away), or when the folder exists without the
    harness stamp.
    """
    version = _tree_hash(paths.bridge_source())
    target = fs2 / paths.BRIDGE_MOD
    with session.file_lock(_lock_path(fs2), _LOCK_WAIT):
        if _current(target, version):
            _hold_for_launch(fs2, held)
            return {"path": str(target), "version": version, "updated": False}
        busy = [u.removeprefix("fso-harness-").removesuffix(".scope")
                for u in scope.active_units()]
        if busy:
            raise HarnessError(EXIT_REFUSED,
                               f"the bridge in {target} is out of date, but harness sessions are "
                               "running",
                               f"stop sessions {', '.join(busy)} (`fsoctl stop <id>`), then "
                               "launch again. Sessions on another game folder count too: "
                               "running scopes do not record which game folder they use")
        if target.exists() and not (target / STAMP).is_file():
            raise HarnessError(EXIT_REFUSED,
                               f"{target} exists but was not installed by fso-harness (no {STAMP})",
                               "move or rename that folder; the harness needs this folder name")
        _replace(fs2, target, version)
        _hold_for_launch(fs2, held)
    return {"path": str(target), "version": version, "updated": True}
