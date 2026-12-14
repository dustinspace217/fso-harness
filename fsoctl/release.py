"""release: which engine an unpacked FSO release starts, and with which library folder.

A release build is run unpacked (`--appimage-extract`) through its AppRun, a shell script that
does three things: find its own folder, put that folder's lib/ in front of LD_LIBRARY_PATH, and
exec bin/<engine>. The harness does the same three things itself (launcher.engine_command), so
the process it starts is the engine from its first instruction and every other part can be told
which file that is.

WHY not run the script (issue #17): the launched path was taken for the engine in several places.
crash_report looked for a core dump of the script, --sound and api_docs read the script's bytes,
and the game's AppRun passes $@ unquoted, so a pilot or mod name with a space reached the engine in
pieces. WHY the library folder belongs to the answer: without it the loader picks the system's
copies of the bundled libraries (release 26.2.0 bundles OpenAL Soft 1.23.1; `ldd` without the folder
named the system's 1.24.2), so a check of the engine alone looks at another program.
"""
import re
from pathlib import Path

_READ_MAX = 4096               # bytes of a script read; the real ones are under 250
# The whole script, blank lines removed. The two forms are the game's (unquoted $@) and qtFRED's,
# in all twelve unpacked releases and nightlies looked at (25.0.1 to 26.2.0, 2026-12-14). WHY the
# whole text and not its exec line: the harness stands in for the script, so a script that does
# anything else must still be run.
_APPRUN = re.compile(
    r'#!/bin/(?:ba)?sh\n'
    r'HERE=\$\(dirname \$\(readlink -f "\$\{0\}"\)\)\n'
    r'export LD_LIBRARY_PATH="?\$\{HERE\}"?/lib:"?\$LD_LIBRARY_PATH"?\n'
    r'exec "?\$\{HERE\}"?/bin/((?:fs2_open|qtfred)_[^\s"/$`\\]+)"? (?:\$@|"\$@")\n')


def engine_of(binary: str) -> tuple[str, str] | None:
    """Return (engine file, library folder) when `binary` is a release's AppRun, else None.

    None means: run `binary` itself. That is an ordinary engine, a script that is not exactly
    AppRun's, an AppRun whose engine is not there, or an unreadable file (the launch's own check
    reports that one). Also an engine under a path with "=" in it: env, which starts it, would
    read the path as one more variable.
    """
    script = Path(binary)
    try:
        with open(script, "rb") as f:
            head = f.read(_READ_MAX)
        if not head.startswith(b"#!"):
            return None
        text = re.sub(r"\n\s*\n", "\n", head.decode("utf-8", errors="replace").rstrip()) + "\n"
        m = _APPRUN.fullmatch(text)
        if not m:
            return None
        here = script.resolve().parent          # what readlink -f and dirname give the script
        engine = here / "bin" / m.group(1)
        if "=" in str(engine) or not engine.is_file():
            return None
    except OSError:
        return None
    return str(engine), str(here / "lib")
