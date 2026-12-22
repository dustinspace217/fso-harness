"""doctor: what a workflow needs on this machine, and what is missing, before it is run (issue #95).

Without it an agent met missing pieces one failed run at a time. Run through the MCP server it
sees that server's environment, which was captured when the server was registered and can differ
from the shell's.

Static checks only: it starts no engine and writes no file; what that cannot tell stands in the
reply's `confirm`. Missing pieces are a finding, not a failure (exit 0). Which program stops a
launch was measured by hiding one at a time (2026-12-21): without xdotool, import or identify it
runs, and only a screenshot fails; with Weston no Xvfb is needed.
"""
import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import compare, display, paths, platform
from .cli import register
from .errors import HarnessError
from .platform import programs

WORKFLOWS = ("launch", "compare", "validate", "fred", "replay", "build")
_SESSIONS = ("launch", "compare", "validate", "fred", "replay")      # those that start an engine
_BOTH = ("linux", "windows")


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
    systems: tuple[str, ...] = ("linux",)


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
        return None if os.access(value, os.X_OK) else f"{name}={value} is not executable"
    return check


def _said(ask: Callable[[], object]) -> Callable[[], str | None]:
    """Return a verb's own check as one of these: `ask` raises HarnessError for a missing piece."""
    def check() -> str | None:
        try:
            ask()
        except HarnessError as e:
            return e.message
        return None
    return check


def _user_session() -> str | None:
    """Every Linux session and build runs in a scope of the user's own systemd."""
    if not programs.find("systemd-run"):
        return "systemd-run is not on PATH"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return "XDG_RUNTIME_DIR is not set"
    return None if Path(runtime, "systemd", "private").exists() else (
        f"no systemd user session answers in {runtime}")


def _some_display() -> str | None:
    """A launch takes Weston, or Xvfb when Weston cannot run (display.choose)."""
    why = display._why_not_weston("real")
    return None if why is None or programs.find("Xvfb") else f"{why}, and Xvfb is not on PATH"


_XVFB = "install Xvfb"
_MAGICK = "install ImageMagick"
NEEDS = (
    Need("Linux", lambda: None if platform.NAME == "linux" else "no editor sessions on Windows yet",
         "use a Linux machine", stops=("fred",), systems=_BOTH),
    Need("FS2PATH", _said(paths.fs2path), "set it to the folder with root_fs2.vp",
         stops=_SESSIONS, systems=_BOTH),
    Need("FSO_BIN", _build("FSO_BIN"), "set it to an engine build, or pass --binary",
         stops=("launch",), systems=_BOTH),
    Need("FSO_BIN_DEBUG or FSO_BIN", _build("FSO_BIN_DEBUG", "FSO_BIN"),
         "set one to an engine build, or pass --binary", stops=("validate",),
         systems=_BOTH),
    Need("FSO_BIN_DEBUG", _build("FSO_BIN_DEBUG"), "set it to a debug build of the engine",
         limits=("validate",), lost="most warnings: only a debug build prints them", systems=_BOTH),
    Need("QTFRED_BIN", _build("QTFRED_BIN"), "set it to a qtFRED build, or pass --binary",
         stops=("fred",)),
    Need("systemd user session", _user_session, "log in with a systemd user session (`loginctl "
         "enable-linger` keeps one without a login)", stops=WORKFLOWS),
    Need("a virtual display", _some_display, _XVFB, stops=("launch", "validate", "fred", "replay")),
    Need("Xvfb", _program("Xvfb"), _XVFB + ', or put "display": "weston" in compare\'s launch',
         stops=("compare",)),
    Need("Weston on a GPU", lambda: display._why_not_weston("real"), "see why; Xvfb serves instead",
         limits=("launch", "validate", "fred", "replay"), lost="speed: sessions draw in software"),
    Need("xdotool", _program("xdotool"), "install xdotool", stops=("compare", "fred"),
         limits=("launch", "replay"), lost="screenshots, keys and the mouse"),
    Need("import and identify", lambda: _program("import")() or _program("identify")(), _MAGICK,
         stops=("compare",), limits=("launch", "fred", "replay"), lost="screenshots"),
    Need("magick", _said(compare._magick), _MAGICK, stops=("compare",), systems=_BOTH),
    Need("tesseract", _program("tesseract"), "install tesseract", limits=("fred",),
         lost="fred_check, which reads the editor's message"),
    Need("cmake", _program("cmake"), "install cmake; a tree that was configured with another "
         "cmake uses that one", limits=("build",), lost="builds of a tree that records no cmake",
         systems=_BOTH),
)


def doctor(workflow: str | None = None) -> dict:
    """Check the needs of one workflow, or of all; return {"platform", "ready" (workflow: can it
    run, as far as this can tell), "missing" (what, why, fix, the workflows it `stops` and those it
    only `limits`, with what is `lost`), "found", "confirm"}."""
    chosen = WORKFLOWS if workflow is None else (workflow,)
    ready = dict.fromkeys(chosen, True)
    missing, found = [], []
    for need in NEEDS:
        stops, limits = ([w for w in chosen if w in part] for part in (need.stops, need.limits))
        if platform.NAME not in need.systems or not (stops or limits):
            continue
        why = need.check()
        if why is None:
            found.append(need.what)
            continue
        row = {"what": need.what, "why": why, "fix": need.fix, "stops": stops}
        missing.append({**row, "limits": limits, "lost": need.lost} if limits else row)
        ready.update(dict.fromkeys(stops, False))
    return {"platform": platform.NAME, "ready": ready, "missing": missing, "found": found,
            "confirm": "only a launch shows whether a build starts, and reads free video memory"}


def _cfg_doctor(p: argparse.ArgumentParser) -> None:
    """Add the `doctor` verb's arguments."""
    p.add_argument("--for", dest="workflow", choices=WORKFLOWS,
                   help="check one workflow only (default: all)")


@register("doctor", "what each workflow needs on this machine and what is missing", _cfg_doctor)
def _cli_doctor(args: argparse.Namespace) -> dict:
    """CLI wrapper for doctor()."""
    return doctor(args.workflow)
