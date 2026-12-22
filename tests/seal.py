"""The seal: no test reaches the desktop of the person running it, unless it is marked as one that
needs the real thing, and no mutation run starts outside its jail.

WHY: on 2026-12-21 a session fixture in conftest.py ran `systemctl --user revert` once per pytest
session. mutmut runs one session per mutant, the user's systemd reloaded 64 times in a minute, then
took KWin and Plasma for gone and stopped them: the user was logged out and lost every open program.

conftest.py imports this file BEFORE anything of fsoctl, because in a mutation run fsoctl is
deliberately broken code and importing it runs it. So: nothing of fsoctl may be imported here.
"""
import contextlib
import os
import sys
from pathlib import Path

# A path under /nonexistent cannot be created by a test, so nothing can ever listen there.
NOWHERE = "/nonexistent/fso-harness-tests"
# Variable -> what a sealed process has instead; None = the variable is taken out.
# systemctl finds the user's systemd through XDG_RUNTIME_DIR alone (checked 2026-12-21: with only
# the bus address replaced it still answered), so the first two are both needed. The others lead to
# the login manager, the desktop's windows, its logout handshake (envsetup.py) and its sound.
SEALED = {"XDG_RUNTIME_DIR": NOWHERE, "DBUS_SESSION_BUS_ADDRESS": f"unix:path={NOWHERE}/bus",
          "DBUS_SYSTEM_BUS_ADDRESS": f"unix:path={NOWHERE}/system-bus",
          "DISPLAY": None, "WAYLAND_DISPLAY": None, "XAUTHORITY": None, "SESSION_MANAGER": None,
          "PULSE_SERVER": None, "PIPEWIRE_REMOTE": None}
# Marks of the tests that need the real thing. Everything else runs sealed.
LIVE_TIERS = ("engine", "qtfred", "vulkan", "sound", "live_systemd")
_KEPT = "FSO_HARNESS_TESTS_REAL_"    # prefix under which the real values wait for unseal()
# What tests/mutate.sh puts into its otherwise empty /run. On a real system only root can write
# there, so a /run that holds this and nothing else proves the jail; "not systemd" would not (a
# container with another first process can still see the desktop's sockets).
JAIL_MARK = "fso-harness-mutation-jail"


def seal(env) -> None:
    """Take the desktop's addresses out of `env` (os.environ), keeping them under _KEPT names.
    Safe to repeat: an xdist worker inherits a sealed environment and must not keep that."""
    for var, nowhere in SEALED.items():
        if env.get(var) == nowhere:    # sealed already, or never set and not to be set
            continue
        if var in env:
            env[_KEPT + var] = env.pop(var)
        if nowhere is not None:
            env[var] = nowhere


def unseal(env) -> None:
    """Put back what seal() took out; a variable that was not set goes away again. One that was
    given another value meanwhile keeps it: the pytest-xvfb plugin sets DISPLAY to a virtual
    display of its own, and the user's real one must not replace that."""
    for var, nowhere in SEALED.items():
        real = env.pop(_KEPT + var, None)
        if env.get(var) != nowhere:
            continue
        if real is not None:
            env[var] = real
        elif nowhere is not None:
            del env[var]


@contextlib.contextmanager
def lifted():
    """The real addresses for the time of a `with` block, sealed again after it whatever happens."""
    unseal(os.environ)
    try:
        yield
    finally:
        if sys.platform == "linux":
            seal(os.environ)


def real_runtime_dir() -> str:
    """The user's real runtime folder, sealed or not, for a test that needs that disk area only."""
    kept, now = os.environ.get(_KEPT + "XDG_RUNTIME_DIR"), os.environ.get("XDG_RUNTIME_DIR")
    return kept or (now if now != NOWHERE else None) or f"/run/user/{os.getuid()}"


def is_live(item) -> bool:
    """True if this collected test needs the user's real systemd or desktop."""
    return any(item.get_closest_marker(m) for m in LIVE_TIERS)


def in_jail(run: Path = Path("/run"), first: Path = Path("/proc/1/comm")) -> bool:
    """True only inside the jail tests/mutate.sh makes: its mark is all there is in /run, and
    process 1 is the jail's own. Anything that cannot be read counts as "no"."""
    try:
        return ([p.name for p in run.iterdir()] == [JAIL_MARK]
                and first.read_text(encoding="utf-8").strip() == "bwrap")
    except OSError:
        return False


def mutation_refusal(here: Path, environ, jailed: bool) -> str | None:
    """Why these tests may not run here, or None. A mutant is deliberately broken code: a signal
    to the wrong process or a wrong folder reaches past any stub, so it runs in the jail only."""
    if ("mutants" in here.parts or "MUTANT_UNDER_TEST" in environ) and not jailed:
        return ("mutation tests run only in their jail, so a mutant cannot touch the desktop: "
                "bounded-run tests/mutate.sh <mutmut run arguments>")
    return None


def close(environ=os.environ) -> None:
    """What conftest.py does first: refuse a mutation run outside the jail, then seal."""
    refusal = mutation_refusal(Path(__file__).resolve(), environ, in_jail())
    if refusal:
        # Straight to the terminal: mutmut swallows what pytest prints, and a run that stops
        # without a reason invites somebody to work around it. SystemExit, because pytest turns
        # any ordinary exception in a conftest into a report and may carry on.
        os.write(2, f"\n{refusal}\n".encode())
        raise SystemExit(4)
    if sys.platform == "linux":
        seal(environ)
