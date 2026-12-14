"""release: which engine an unpacked FSO release starts, and with which library folder.

A release build is run unpacked (`--appimage-extract`) through its AppRun, a shell script that
does three things: find its own folder, put that folder's lib/ in front of LD_LIBRARY_PATH, and
exec bin/<engine>. The harness does the same three things itself (launcher.engine_command), so
the process it starts becomes the engine (env execs it, under the same pid) and every other part can
be told which file that is.

WHY not run the script (issue #17): the launched path was taken for the engine in several places.
crash_report looked for a core dump of the script, --sound and api_docs read the script's bytes,
and the game's AppRun passes $@ unquoted, so a pilot or mod name with a space reached the engine in
pieces. WHY the library folder belongs to the answer: without it the loader picks the system's
copies of the bundled libraries (release 26.2.0 bundles OpenAL Soft 1.23.1; `ldd` without the folder
named the system's 1.24.2), so a check of the engine alone looks at another program.
"""
import re
from pathlib import Path

_SIZE_MAX = 4096               # bytes; a longer script is not an AppRun (the real ones: under 250)
_EXEC = r'exec "?\$\{HERE\}"?/bin/((?:fs2_open|qtfred)_[\w.+-]+)"? (?:\$@|"\$@")\n'
# The whole script, blank lines removed. The two forms are the game's (unquoted $@) and qtFRED's,
# in all twelve unpacked releases and nightlies looked at (25.0.1 to 26.2.0, 2026-12-14). WHY the
# whole text and not its exec line: the harness stands in for the script, so a script that does
# anything else must still be run.
_APPRUN = re.compile(
    r'#!/bin/(?:ba)?sh\n'
    r'HERE=\$\(dirname \$\(readlink -f "\$\{0\}"\)\)\n'
    r'export LD_LIBRARY_PATH="?\$\{HERE\}"?/lib:"?\$LD_LIBRARY_PATH"?\n' + _EXEC)


def _read(binary: str) -> tuple[str, Path] | None:
    """Return (the script's text without blank lines, its real folder) when `binary` is a script
    of _SIZE_MAX bytes at most, else None (an engine, an unreadable file)."""
    script = Path(binary)
    try:
        with open(script, "rb") as f:
            head = f.read(_SIZE_MAX + 1)
        if not head.startswith(b"#!") or len(head) > _SIZE_MAX:
            return None
        here = script.resolve().parent          # what readlink -f and dirname give the script
    except OSError:
        return None
    text = re.sub(r"\n\s*\n", "\n", head.decode("utf-8", errors="replace").rstrip()) + "\n"
    return text, here


def named_engine(binary: str) -> str | None:
    """Return the engine file an AppRun names in its exec line, whatever else the script does;
    None when there is no such line or no such file. Enough to read the engine (features.of), not
    to start it: that takes engine_of."""
    found = _read(binary)
    m = re.search("(?m)^" + _EXEC, found[0]) if found else None
    if not found or not m:
        return None
    engine = found[1] / "bin" / m.group(1)
    try:
        return str(engine) if engine.is_file() else None
    except OSError:                              # a folder this account may not search
        return None


def engine_of(binary: str) -> tuple[str, str] | None:
    """Return (engine file, library folder) when `binary` is a release's AppRun, else None.

    None means: run `binary` itself. That is an ordinary engine, a script that is not exactly
    AppRun's, an AppRun whose engine is not there, or an unreadable file (the launch's own check
    reports that one). Also a release under a path with "=", ":" or ";" in it: env, which starts the
    engine, would read "a=b/..." as one more variable, and the loader splits its list at the other
    two.
    """
    found, engine = _read(binary), named_engine(binary)
    if not found or not engine or not _APPRUN.fullmatch(found[0]):
        return None
    if any(c in engine for c in "=:;"):
        return None
    return engine, str(found[1] / "lib")


def library_path(lib_dir: str, kept: str | None) -> str:
    """Return LD_LIBRARY_PATH for a release's engine: its library folder, then what the caller had.
    One function for the engine (launcher.engine_command) and for the check of what it will load
    (sound.check_device_names), which is worth something only while the two agree."""
    return ":".join(p for p in (lib_dir, kept) if p)
