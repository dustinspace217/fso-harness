"""Ask why a pixel looks the way it does: `launch --renderdoc`, `capture_frame`, `explain_pixel`.

RenderDoc records one frame of a session (every draw, picture and shader, with the engine's call
stack for each draw). The separate explain-pixel tool (github.com/dustinspace217/explain-pixel) then
says which draw gave a pixel its colour, with which shader and textures and from which line of FSO.

Both programs are optional: without them only these three things are refused, by name. Linux and
Vulkan only so far. RenderDoc's window program is never started from here: it runs "adb root" on
every Android device it finds, and explain-pixel is what keeps it in a box (2026-12-27).
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import launcher, platform, session, xinput
from .cli import register
from .errors import (
    EXIT_FAILED,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    HarnessError,
)

TOOL_VAR = "EXPLAIN_PIXEL"
_WINDOWS = "the README of github.com/dustinspace217/explain-pixel (What has been tried)"
# RenderDoc reads its own key from the X server once a frame, so a tap can fall between two frames.
CAPTURE_KEY, CAPTURE_HOLD_MS = "F12", 600
KEEP_CAPTURES = 10  # a capture is about 50 to 300 MB; the oldest of ours go when a new one is made
_CAPTURE = re.compile(r"s[0-9a-f]{8}_\w+\.rdc")   # <session>_<what RenderDoc adds>
_PICTURE = re.compile(r".+\.explained\.png")
_HOOK_TIMEOUT = 30
_PRINT_HOOK = (
    "import json, os; print('HOOK' + json.dumps({k: v for k, v in os.environ.items() "
    "if 'RENDERDOC' in k and v and 'LOG' not in k}))"
)


def captures_dir() -> Path:
    """Where captures are kept: on disk, as the run folder is a RAM disk. Created if absent."""
    root = (
        Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        / "fso-harness"
        / "captures"
    )
    root.mkdir(parents=True, exist_ok=True)
    return root


def check_request(kind: str, renderer: str, role: str | None, network: str | None) -> None:
    """Refuse a `launch --renderdoc` that cannot work, before anything is created."""
    platform.needs_linux("--renderdoc", _WINDOWS)
    if kind != "game" or role == "standalone" or renderer != "vulkan" or network == "sandbox":
        raise HarnessError(
            EXIT_USAGE,
            "--renderdoc is for game sessions on Vulkan, outside the sandbox",
            "add --vulkan; OpenGL capture is not wired up yet",
        )
    if not shutil.which("renderdoccmd"):
        raise HarnessError(
            EXIT_NOT_FOUND, "renderdoccmd is not installed", "install RenderDoc (dnf: renderdoc)"
        )


def hook_env(sid: str) -> dict[str, str]:
    """The variables that make Vulkan load RenderDoc's layer in the engine, for session `sid`.

    Asked from the installed RenderDoc (it starts a Python that prints what it was given), because
    one of them packs all capture options into a string whose layout belongs to that version. Call
    stacks are recorded for draws only: for every call they slow the game down badly.
    """
    command = [
        "renderdoccmd",
        "capture",
        "--wait-for-exit",
        "--capture-file",
        str(captures_dir() / sid),
        "--opt-capture-callstacks",
        "--opt-capture-callstacks-only-actions",
        "--opt-ref-all-resources",
        sys.executable,
        "-c",
        _PRINT_HOOK,
    ]
    try:
        out = subprocess.run(
            command, capture_output=True, text=True, timeout=_HOOK_TIMEOUT, check=False
        ).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HarnessError(
            EXIT_FAILED, f"renderdoccmd did not run: {e}", "try `renderdoccmd version`"
        ) from None
    line = next((row for row in out.splitlines() if row.startswith("HOOK")), None)
    try:
        env = json.loads(line[4:]) if line else {}
    except ValueError:      # another line got mixed into ours
        env = {}
    if "RENDERDOC_CAPOPTS" not in env or "ENABLE_VULKAN_RENDERDOC_CAPTURE" not in env:
        raise HarnessError(
            EXIT_FAILED,
            "renderdoccmd did not say how to attach RenderDoc",
            f"it printed: {out.strip()[-300:]}",
        )
    return env


def _ours(sid: str) -> set[Path]:
    return set(captures_dir().glob(f"{sid}_*.rdc"))


def _written(path: Path) -> float:
    """When a file was written; 0 when another session's clean-up has just removed it."""
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0


def _drop_oldest(keep: Path, ours: re.Pattern) -> list[str]:
    """Delete the oldest files called like `ours` beyond KEEP_CAPTURES, never `keep`; returns their
    names. The patterns are strict: people drop captures of their own into this folder."""
    found = [p for p in captures_dir().iterdir() if ours.fullmatch(p.name)]
    found.sort(key=_written, reverse=True)
    old = [p for p in found[KEEP_CAPTURES:] if p != keep]
    for p in old:
        p.unlink(missing_ok=True)
    return [p.name for p in old]


def capture_frame(sid: str, timeout: float = 60) -> dict:
    """Record the session's next frame. Returns {"capture": path, "bytes", "removed": [names]}."""
    sess = launcher.require_running(sid)
    if not sess.switches.get("renderdoc"):
        raise HarnessError(
            EXIT_REFUSED,
            f"session {sid} was not launched with --renderdoc",
            "RenderDoc attaches only at launch: launch again with --vulkan --renderdoc",
        )
    before = _ours(sid)
    xinput.keys(sid, [CAPTURE_KEY], hold_ms=CAPTURE_HOLD_MS)
    deadline, size = time.monotonic() + timeout, -1
    while time.monotonic() < deadline:
        new = _ours(sid) - before
        if new:
            path = max(new, key=lambda p: p.stat().st_mtime)
            now = path.stat().st_size
            if now and now == size:  # RenderDoc writes it in one go; two equal looks: done
                return {"capture": str(path), "bytes": now, "removed": _drop_oldest(path, _CAPTURE)}
            size = now
        launcher.require_running(sid)  # an engine that died writes no capture: say that instead
        time.sleep(0.5)
    raise HarnessError(
        EXIT_TIMEOUT,
        f"no capture appeared in {timeout:g} s",
        "is the game drawing? `screenshot` shows RenderDoc's line at the top when it is attached",
    )


def _tool() -> str:
    """The explain-pixel program: $EXPLAIN_PIXEL, else on PATH."""
    named = os.environ.get(TOOL_VAR)
    found = shutil.which(named or "explain-pixel")
    if not found:
        raise HarnessError(
            EXIT_NOT_FOUND,
            f"{named or 'explain-pixel'} was not found",
            "get it from github.com/dustinspace217/explain-pixel and put it on PATH, "
            f"or name it in {TOOL_VAR}",
        )
    return found


def explain_pixel(capture: str, at: list[int], full: bool = False, timeout: float = 180) -> dict:
    """Explain pixels of a capture. Returns {"capture", "picture", "pixels": [{"pixel", "text"}]}.

    at: x1 y1 x2 y2 ... from the top left; empty: only the picture (a PNG in our folder), to
    choose pixels from. full: each pixel also carries the whole trace as data.
    """
    platform.needs_linux("the explain_pixel verb", _WINDOWS)
    path = Path(capture).expanduser()
    if len(at) % 2:
        raise HarnessError(
            EXIT_USAGE, "pixels come in pairs", "e.g. explain_pixel FRAME.rdc 640 360"
        )
    if not path.is_file():
        raise HarnessError(
            EXIT_NOT_FOUND, f"no such capture: {capture}", "capture_frame prints the path"
        )
    # In our folder also for a capture from elsewhere: no picture of the caller's is replaced.
    picture = captures_dir() / f"{path.stem}.explained.png"
    picture.unlink(missing_ok=True)   # an older one must not pass for this capture's
    command = [
        _tool(),
        str(path.resolve()),
        "--json",
        "--picture",
        str(picture.resolve()),
        f"--timeout={timeout:g}",
        "--",
        *map(str, at),
    ]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout + 30, check=False
        )
        answer = json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        raise HarnessError(
            EXIT_TIMEOUT, "explain-pixel did not answer", "try fewer pixels"
        ) from None
    except (OSError, ValueError) as e:
        raise HarnessError(
            EXIT_FAILED, f"explain-pixel gave no usable answer: {e}", "run it by hand to see why"
        ) from None
    if not answer.get("ok"):
        raise HarnessError(
            EXIT_FAILED,
            f"explain-pixel: {answer.get('error')}",
            "is it a capture this machine can replay?",
        )
    _drop_oldest(picture, _PICTURE)
    keep = None if full else ("pixel", "text", "error")
    pixels = [p if keep is None else {k: p[k] for k in keep if k in p} for p in answer["pixels"]]
    return {
        "capture": str(path),
        "picture": str(picture),
        "pixels": pixels,
        "notes": answer.get("notes", []),
    }


def run_env(sess: session.Session) -> dict[str, str]:
    """What the runner adds to the engine's environment; {} without --renderdoc."""
    return hook_env(sess.id) if sess.switches.get("renderdoc") else {}


def _configure_capture(p: argparse.ArgumentParser) -> None:
    p.add_argument("id")
    p.add_argument("--timeout", type=float, default=60)


@register(
    "capture_frame",
    "record one frame with RenderDoc (session launched with --renderdoc)",
    _configure_capture,
)
def _cli_capture(args: argparse.Namespace) -> dict:
    """CLI wrapper for capture_frame()."""
    return capture_frame(args.id, args.timeout)


def _configure_explain(p: argparse.ArgumentParser) -> None:
    p.add_argument("--full", action="store_true", help="also return the whole trace as data")
    p.add_argument("--timeout", type=float, default=180)
    p.add_argument("capture", help="a .rdc file (capture_frame prints its path)")
    p.add_argument(
        "at",
        type=int,
        nargs="*",
        metavar="X Y",
        help="pixels, from the top left; none: only save the picture",
    )


@register(
    "explain_pixel",
    "why a pixel of a captured frame looks like it does: draw, shader, code line",
    _configure_explain,
)
def _cli_explain(args: argparse.Namespace) -> dict:
    """CLI wrapper for explain_pixel()."""
    return explain_pixel(args.capture, args.at, args.full, args.timeout)
