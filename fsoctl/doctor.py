"""doctor: what a workflow needs on this machine, and what is missing, before it is run (issue #95).

Without it an agent met missing pieces one failed run at a time. It starts no engine and writes no
file; what that cannot tell stands in the reply's `confirm`. Missing pieces are a finding, not a
failure (exit 0). Which program stops a launch was measured by hiding one at a time (2026-12-21):
without xdotool, import or identify it runs, and only a screenshot fails; with Weston no Xvfb is
needed; without ss it warns, wrongly, that the game has no network.
"""
import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import compare, display, launcher, paths, platform
from .cli import register
from .errors import HarnessError
from .platform import programs

WORKFLOWS = ("launch", "compare", "validate", "fred", "replay", "build")
_SESSIONS = ("launch", "compare", "validate", "fred", "replay")      # those that start an engine


@dataclass(frozen=True)
class Need:
    """One piece. `check` returns None when it is there, else why not. A workflow in `stops` does
    not run without it; one in `limits` runs but lacks what `lost` says."""

    what: str
    check: Callable[[], str | None]
    fix: str
    stops: tuple[str, ...] = ()
    limits: tuple[str, ...] = ()
    lost: str = ""
    windows: bool = False               # needed there too; the rest is for Linux alone


def _program(name: str) -> Callable[[], str | None]:
    """Return the check for a program on PATH, looked up as the harness itself does."""
    return lambda: None if programs.find(name) else f"{name} is not on PATH"


def _build(*names: str) -> Callable[[], str | None]:
    """Return the check for an engine or editor named by the first set variable of `names`."""
    def check() -> str | None:
        name = next((n for n in names if os.environ.get(n)), None)
        if name is None:
            return f"{' and '.join(names)} not set"
        value = os.environ[name]
        if not Path(value).is_file():
            return f"{name}={value} is not a file"
        return None if os.access(value, os.X_OK) else f"{name}={value} may not be run (chmod +x)"
    return check


def _passes(ask: Callable[[], object]) -> Callable[[], None]:
    """Return a verb's own check as one of these: `ask` raises (see doctor) for a missing piece."""
    def check() -> None:
        ask()
    return check


def _run_folder() -> str | None:
    """Sessions live under the runtime root, which a launch creates when it is not there."""
    launcher._check_run_folder()                    # Windows: the path must be ASCII
    root = paths.runtime_root_path().absolute()
    there = next(p for p in (root, *root.parents) if p.exists())
    return None if os.access(there, os.W_OK | os.X_OK) else f"{root}: {there} cannot be written"


def _user_session() -> str | None:
    """Every Linux session and build runs in a scope of the user's own systemd."""
    if not programs.find("systemd-run"):
        return "systemd-run is not on PATH"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return "XDG_RUNTIME_DIR is not set"
    socket = Path(runtime, "systemd", "private")
    return None if socket.exists() else f"no systemd user session: {socket} is not there"


def _some_display() -> str | None:
    """A launch takes Weston, or Xvfb when Weston cannot run (display.choose)."""
    why = display._why_not_weston("real")
    return None if why is None or programs.find("Xvfb") else f"{why}, and Xvfb is not on PATH"


_XVFB = "install Xvfb"
_MAGICK = "install ImageMagick 7, the version with a `magick` program"


def _needs() -> tuple[Need, ...]:
    """Return the table."""
    return (
        Need("Linux", lambda: None if platform.NAME == "linux" else "no editor sessions here yet",
             "use a Linux machine", stops=("fred",), windows=True),
        Need("FS2PATH", _passes(paths.fs2path), "set it to the folder with root_fs2.vp",
             stops=_SESSIONS, windows=True),
        Need("FSO_BIN", _build("FSO_BIN"), "set it to an engine build, or pass --binary",
             stops=("launch",), limits=("compare",), lost="renderer_compare without --binary",
             windows=True),
        Need("FSO_BIN_DEBUG or FSO_BIN", _build("FSO_BIN_DEBUG", "FSO_BIN"),
             "set one to an engine build, or pass --binary", stops=("validate",), windows=True),
        Need("FSO_BIN_DEBUG", _build("FSO_BIN_DEBUG"), "set it to a debug build of the engine",
             limits=("validate",), lost="most warnings, unless FSO_BIN is a debug build",
             windows=True),
        Need("QTFRED_BIN", _build("QTFRED_BIN"), "set it to a qtFRED build, or pass --binary",
             stops=("fred",)),
        Need("a run folder", _run_folder,
             "set FSO_HARNESS_RUNTIME to a folder of yours whose path has no accented or other "
             "non-English letter; for the MCP server, then register it again",
             stops=_SESSIONS, windows=True),
        Need("free memory", platform.scope.room_for_engine, "close programs or other sessions",
             stops=_SESSIONS, windows=True),
        Need("systemd user session", _user_session, "run it in a login session with systemd; "
             "without one, `loginctl enable-linger` and XDG_RUNTIME_DIR=/run/user/<your user id>",
             stops=WORKFLOWS),
        Need("a virtual display", _some_display, _XVFB,
             stops=("launch", "validate", "fred", "replay")),
        Need("Xvfb", _program("Xvfb"), _XVFB, stops=("compare",),
             limits=("launch", "validate", "fred"), lost="sessions while video memory is short"),
        Need("Weston on a GPU", lambda: display._why_not_weston("real"), "see why; Xvfb, when "
             "installed, serves instead", limits=("launch", "validate", "fred"),
             lost="speed: sessions draw in software"),
        Need("Weston, for replay", lambda: display._why_not_weston("real"), "see why",
             limits=("replay",), lost="replays of what was recorded on Weston"),
        Need("Xvfb, for replay", _program("Xvfb"), _XVFB,
             limits=("replay",), lost="replays of what was recorded on Xvfb"),
        Need("xdotool", _program("xdotool"), "install xdotool", stops=("compare", "fred"),
             limits=("launch", "replay"), lost="screenshots, keys and the mouse"),
        Need("import and identify", lambda: _program("import")() or _program("identify")(), _MAGICK,
             stops=("compare",), limits=("launch", "fred", "replay"),
             lost="screenshots; in the editor also fred_selection, fred_select and fred_check"),
        Need("magick", _passes(compare._magick), _MAGICK, stops=("compare",), windows=True),
        Need("tesseract", _program("tesseract"), "install tesseract", limits=("fred",),
             lost="fred_selection, fred_select and fred_check, which read the editor's text"),
        Need("ss", _program("ss"), "install iproute (iproute2)",
             limits=("launch", "compare", "validate", "replay"),
             lost="the check of the network port: each launch warns that networking is off"),
        Need("cmake", _program("cmake"), "install cmake; a tree that was configured with "
             "another cmake uses that one", limits=("build",),
             lost="builds of a tree that records no cmake", windows=True),
    )


_CONFIRM = (
    (_SESSIONS, "only a launch shows whether a build starts and whether video memory is enough; "
     "FS2PATH's contents, and whether it can be written, are not looked at; running sessions are "
     "not counted (`list`), and a launch is refused at FSO_HARNESS_MAX_SESSIONS (3)"),
    (("replay",), "a replay runs on the kind of display its recording ran on, and on no other"),
    (("build",), "a build also needs a configured tree and that tree's own compiler"))


def doctor(workflow: str | None = None) -> dict:
    """Check the needs of one workflow, or of all; return {"platform", "ready" (workflow: can it
    run, as far as this can tell), "missing" (what, why, fix, the workflows it `stops` and those it
    only `limits`, with what is `lost`), "found", "confirm"}."""
    chosen = WORKFLOWS if workflow is None else (workflow,)
    ready = dict.fromkeys(chosen, True)
    missing, found = [], []
    for need in _needs():
        stops, limits = ([w for w in chosen if w in part] for part in (need.stops, need.limits))
        if not (stops or limits) or (platform.NAME == "windows" and not need.windows):
            continue
        try:
            why = need.check()
        except (HarnessError, OSError) as e:     # OSError: another user's folder, on Python 3.12
            why = getattr(e, "message", str(e))
        if why is None:
            found.append(need.what)
            continue
        row = {"what": need.what, "why": why, "fix": need.fix, "stops": stops}
        missing.append({**row, "limits": limits, "lost": need.lost} if limits else row)
        ready.update(dict.fromkeys(stops, False))
    return {"platform": platform.NAME, "ready": ready, "missing": missing, "found": found,
            "confirm": [text for workflows, text in _CONFIRM if set(chosen) & set(workflows)]}


def _cfg_doctor(p: argparse.ArgumentParser) -> None:
    """Add the `doctor` verb's arguments."""
    p.add_argument("--for", dest="workflow", choices=WORKFLOWS,
                   help="check one workflow only (default: all)")


@register("doctor", "what each workflow needs on this machine and what is missing", _cfg_doctor)
def _cli_doctor(args: argparse.Namespace) -> dict:
    """CLI wrapper for doctor()."""
    return doctor(args.workflow)
