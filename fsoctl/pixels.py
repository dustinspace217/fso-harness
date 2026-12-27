"""Ask why a pixel looks the way it does: `launch --renderdoc`, `capture_frame`, `explain_pixel`.

RenderDoc records one frame of a session (every draw, picture and shader, with the engine's call
stack for each draw). The separate explain-pixel tool (github.com/dustinspace217/explain-pixel) then
says which draw gave a pixel its colour, with which shader and textures and from which line of FSO.

Both programs are optional: without them only these three things are refused, by name. Vulkan only.
RenderDoc's window program is never started from here: it runs "adb root" on every Android device
it finds, and explain-pixel is what keeps it from that (2026-12-27).

Two ways in, one per system. On Linux the engine gets RenderDoc's variables and Vulkan loads its
layer; the capture key goes through the session's own X server. On Windows those variables carry no
options, so the engine is started suspended, `renderdoccmd inject` goes in, and only then does it
run (win_runner); no key reaches a hidden desktop, so explain-pixel asks over RenderDoc's own
connection to the engine.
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
    EXIT_ENGINE,
    EXIT_FAILED,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    HarnessError,
)

TOOL_VAR = "EXPLAIN_PIXEL"
# RenderDoc reads its own key from the X server once a frame, so a tap can fall between two frames.
CAPTURE_KEY, CAPTURE_HOLD_MS = "F12", 600
KEEP_CAPTURES = 10  # a capture is about 50 to 300 MB; the oldest of ours go when a new one is made
_CAPTURE = re.compile(r"s[0-9a-f]{8}_\w+\.rdc")   # <session>_<what RenderDoc adds>
_PICTURE = re.compile(r".+\.explained\.png")
_HOOK_TIMEOUT = 30
# `renderdoccmd inject` returns the port of its new connection to the program, one of these, or a
# small error code (both seen with 1.46, 2026-12-27). A crash gives a much larger number.
_CONNECTIONS = range(38920, 38928)
_OPTIONS = ("--opt-capture-callstacks", "--opt-capture-callstacks-only-actions",
            "--opt-ref-all-resources")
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
    if kind != "game" or role == "standalone" or renderer != "vulkan" or network == "sandbox":
        raise HarnessError(
            EXIT_USAGE,
            "--renderdoc is for game sessions on Vulkan, outside the sandbox",
            "add --vulkan; OpenGL capture is not wired up yet",
        )
    if not renderdoccmd():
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
        *_OPTIONS,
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
    if platform.NAME == "windows":
        answer = _ask_tool([f"--capture-from={sess.engine_pid}"], timeout)
        path = Path(answer["capture"])
        if answer["api"] != "Vulkan":       # the library list cannot tell (renderer.py)
            raise HarnessError(EXIT_ENGINE, f"the engine draws with {answer['api']}, not Vulkan",
                               "read the engine's log (`log`) for why Vulkan did not start")
    else:
        path = _capture_by_key(sid, timeout)
    size = path.stat().st_size
    return {"capture": str(path), "bytes": size, "removed": _drop_oldest(path, _CAPTURE)}


def _capture_by_key(sid: str, timeout: float) -> Path:
    """Press RenderDoc's key and wait for the new file."""
    before = _ours(sid)
    xinput.keys(sid, [CAPTURE_KEY], hold_ms=CAPTURE_HOLD_MS)
    deadline, size = time.monotonic() + timeout, -1
    while time.monotonic() < deadline:
        new = _ours(sid) - before
        if new:
            path = max(new, key=lambda p: p.stat().st_mtime)
            now = path.stat().st_size
            if now and now == size:  # RenderDoc writes it in one go; two equal looks: done
                return path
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


def _ask_tool(args: list[str], timeout: float) -> dict:
    """Run explain-pixel with `args` and return its answer; its own refusals become ours."""
    command = [_tool(), "--json", f"--timeout={timeout:g}", *args]
    unsafe = [a for a in command if set(a) & set('&|<>^%"')]
    if platform.NAME == "windows" and unsafe:
        # The tool is a batch file there, and cmd.exe would act on these.
        raise HarnessError(EXIT_USAGE, f"this name cannot be passed on: {unsafe[0]}",
                           "use a path without & | < > ^ % and quotation marks")
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout + 30, check=False
        )
        answer = json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        raise HarnessError(
            EXIT_TIMEOUT, "explain-pixel did not answer", "try again with a longer --timeout"
        ) from None
    except (OSError, ValueError) as e:
        raise HarnessError(
            EXIT_FAILED,
            f"explain-pixel gave no usable answer: {e}",
            "run it by hand to see why",
        ) from None
    if not answer.get("ok"):
        raise HarnessError(
            EXIT_FAILED,
            f"explain-pixel: {answer.get('error')}",
            "run it by hand to see more; a capture replays only where its graphics card is",
        )
    return answer


def explain_pixel(capture: str, at: list[int], full: bool = False, timeout: float = 180) -> dict:
    """Explain pixels of a capture. Returns {"capture", "picture", "pixels": [{"pixel", "text"}]}.

    at: x1 y1 x2 y2 ... from the top left; empty: only the picture (a PNG in our folder), to
    choose pixels from. full: each pixel also carries the whole trace as data.
    """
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
    answer = _ask_tool(
        ["--picture", str(picture.resolve()), str(path.resolve()), "--", *map(str, at)], timeout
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


def renderdoccmd() -> str | None:
    """RenderDoc's command-line program: on PATH, or where its Windows installer puts it."""
    installed = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "RenderDoc"
    return shutil.which("renderdoccmd") or shutil.which("renderdoccmd", path=str(installed))


def windows_env() -> dict[str, str]:
    """What makes Vulkan load RenderDoc's layer in an engine it is injected into. The layer's
    folder is named too: RenderDoc's installer registers it, the zip download does not."""
    folders = [os.environ.get("VK_ADD_IMPLICIT_LAYER_PATH"), str(Path(renderdoccmd() or "").parent)]
    return {
        "ENABLE_VULKAN_RENDERDOC_CAPTURE": "1",
        "VK_ADD_IMPLICIT_LAYER_PATH": os.pathsep.join(f for f in folders if f),
    }


def inject(sid: str, pid: int) -> None:
    """Windows: put RenderDoc into process `pid`, which must not have run yet."""
    command = [renderdoccmd() or "renderdoccmd", "inject", f"--PID={pid}",
               "--capture-file", str(captures_dir() / sid), *_OPTIONS]
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=_HOOK_TIMEOUT, check=False
        )
        code, said = done.returncode, (done.stdout + done.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        code, said = 0, str(e)
    if code not in _CONNECTIONS:
        raise HarnessError(
            EXIT_FAILED, "RenderDoc could not attach to the engine", f"it said: {said[-300:]}"
        )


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
