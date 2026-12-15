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
# A line that starts an engine, however the rest of the line and the script read.
_NAMES = re.compile(r'(?m)^\s*exec\s+"?\$\{?HERE\}?"?/bin/((?:fs2_open|qtfred)_[\w.+-]+)')
# The two scripts releases ship, the game's and qtFRED's (FSO's AppRun.in files; all twelve unpacked
# releases and nightlies looked at, 25.0.1 to 26.2.0, 2026-12-14). WHY the whole text: the harness
# stands in for the script, so a script that does anything else must still be run.
_SHIPPED = ('''#!/bin/sh
HERE=$(dirname $(readlink -f "${0}"))
export LD_LIBRARY_PATH="${HERE}"/lib:"$LD_LIBRARY_PATH"
exec "${HERE}"/bin/ENGINE $@''', '''#!/bin/bash
HERE=$(dirname $(readlink -f "${0}"))
export LD_LIBRARY_PATH=${HERE}/lib:$LD_LIBRARY_PATH

exec "${HERE}/bin/ENGINE" "$@"''')


def engine_of(binary: str) -> tuple[str | None, str | None]:
    """Return (engine file, library folder) for the path a build is launched by.

    (None, None): no script that names an FSO engine beside it: run `binary`, it is the engine as
    far as anyone can tell. (Also an unreadable file; the launch's own check reports that one.)
    (engine, folder): a release's AppRun as shipped: start the engine with that folder.
    (engine, None): a script that names the engine but is not as shipped, or whose path holds "=",
    ":" or ";" (env, which would start the engine, reads "a=b/..." as one more variable, and the
    loader splits its list at the other two). It has to be run itself, and the engine is the one its
    text names. A script that names two (one behind a condition, say) counts as naming none: hooks
    read from the wrong one would end the session of the other (QA FR-1).
    """
    script = Path(binary)
    try:
        with open(script, "rb") as f:
            head = f.read(_SIZE_MAX + 1)
        if not head.startswith(b"#!"):
            return None, None
        text = head.decode("utf-8", errors="replace")
        names = set(_NAMES.findall(text))
        here = script.resolve().parent          # what readlink -f and dirname give the script
        if len(names) != 1 or not (here / "bin" / min(names)).is_file():
            return None, None
    except OSError:
        return None, None
    name = names.pop()
    engine = str(here / "bin" / name)
    shipped = (len(head) <= _SIZE_MAX
               and text.rstrip() in [form.replace("ENGINE", name) for form in _SHIPPED])
    if not shipped or any(c in engine for c in "=:;"):
        return engine, None
    return engine, str(here / "lib")


def library_path(lib_dir: str, kept: str | None) -> str:
    """Return LD_LIBRARY_PATH for a release's engine: its library folder, then what the caller had.
    One function for the engine (launcher.engine_command) and for the check of what it will load
    (sound.check_device_names), which is worth something only while the two agree."""
    return ":".join(p for p in (lib_dir, kept) if p)
