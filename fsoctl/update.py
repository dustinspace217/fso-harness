"""Tell the user when a newer harness release exists. It never installs anything.

At most once a day, one HTTPS request asks GitHub for the latest release tag of the harness
repository. The request carries no credentials and no parameters: nothing about the user, the
machine or the session is sent. The attempt is written to the state folder before the request
is made, and nothing is asked when it cannot be written, so a full disk, a failed check or a
killed process cannot make it ask more often. (Two commands started in the same instant can
both ask: there is no lock, only that order.) A check holds its caller up for TOTAL_WAIT_SEC at
the very most.
FSO_HARNESS_NO_UPDATE_CHECK set to anything turns the check off altogether.

The one promise of this module: an optional notice never fails or cancels the command that
asked. Every public function returns "nothing" on any error (see _quiet).

One function stands outside "once a day" and the off switch: newest_release() asks GitHub every
time it is called, for `fsoctl update` (selfupdate.py), where a person has asked. It installs
nothing either; fetching the release is that verb's work.

WHY a notice and not an updater (owner, 2026-12-06: "Notification, not silent update"): the
harness starts engines, runs Lua and is driven by agents. Code that installed itself would let
whoever can push to the repository run code on every user's machine, and replacing the code
under a running session breaks that session. So this module only reads one tag name and
compares two version numbers; installing stays a person's decision (README "Updating").
"""
import contextlib
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import paths

RELEASES_URL = "https://api.github.com/repos/dustinspace217/fso-harness/releases/latest"
OFF_ENV = "FSO_HARNESS_NO_UPDATE_CHECK"
_CHECK_EVERY_SEC = 24 * 3600     # how long one answer (or one failure) is kept
_STEP_TIMEOUT_SEC = 2.0          # each network step (connect, TLS, one read) on its own
# The longest a check holds up `fsoctl version` or `fsoctl launch`, whatever the network does. A
# name lookup has no timeout of its own and a reply can arrive in slow pieces, so the request
# runs on a helper thread and is given up on after this long (mcp/server.py lists it in the
# launch budget).
TOTAL_WAIT_SEC = 4.0
# The same two limits for `fsoctl update` (newest_release): there a person has asked and is
# waiting on purpose, and the fetch that follows is given two minutes, so a slow link (a VPN, a
# satellite hop) must not fail at the first step.
ASKED_STEP_SEC = 10.0
ASKED_WAIT_SEC = 20.0
_READ_MAX = 1 << 20              # bytes of the reply read at most; a release record with long
                                 # notes and many attached files stays far below this
_CACHE = "update-check.json"
_WORKER = "fso-harness-update-check"     # the helper thread's name (tests find it by this)
_CACHE_READ_MAX = 4096           # bytes of the cache read at most (the record is about 100)
# The only shape of version this module accepts, from the network, from the cache or from the
# caller: the tag name is the one thing read from GitHub's reply, and it ends up in a message
# shown to the user (and to an agent). ASCII digits only.
_VERSION = re.compile(r"v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})", re.ASCII)


def parse(version: object) -> tuple[int, int, int] | None:
    """Return (major, minor, patch) for "X.Y.Z" or "vX.Y.Z", else None."""
    m = _VERSION.fullmatch(version) if isinstance(version, str) else None
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _plain(version: object) -> str | None:
    """Return `version` rewritten as "X.Y.Z" when it is a version, else None. Everything that
    reaches a message or the cache goes through here, never the text as it arrived."""
    got = parse(version)
    return ".".join(str(n) for n in got) if got else None


def _fetch_latest(step: float = _STEP_TIMEOUT_SEC) -> str | None:
    """Ask GitHub for the latest release and return its version as "X.Y.Z", or None. `step` is
    the limit for each network step.

    None covers every way this can fail (offline, a timeout, a rate limit, a reply that is not
    the expected JSON, a tag that is not a version): a failed check must look exactly like
    "nothing newer", never like an error of the command that asked.
    """
    # Imported here, not at the top: cli imports this module in every fsoctl process, and the
    # HTTP stack added about 8 ms to it (measured 2026-12-06: 20.7 ms with it, 12.6 ms without).
    # Only a check that actually asks, once a day, needs it.
    import http.client  # noqa: PLC0415 - see above: kept out of every fsoctl start
    import urllib.request  # noqa: PLC0415
    req = urllib.request.Request(RELEASES_URL, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "fso-harness-update-check"})
    try:
        with urllib.request.urlopen(req, timeout=step) as resp:
            data = json.loads(resp.read(_READ_MAX))
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        # OSError: no network, DNS, TLS, a timeout, an HTTP error status (urllib's errors are
        # OSErrors). ValueError: not JSON. RecursionError: JSON nested too deep (the tree's rule
        # for every parse, channel.py). HTTPException: a reply cut off mid-way.
        return None
    return _plain(data.get("tag_name")) if isinstance(data, dict) else None


def _fetch_bounded(total: float | None = None,
                   fetch: Callable[[], str | None] | None = None) -> str | None:
    """Run the request (`fetch`, by default _fetch_latest) on a helper thread and wait `total`
    seconds at most for it (by default TOTAL_WAIT_SEC, read at call time).

    WHY a thread: the socket timeout bounds each step, not the whole request, and a name lookup
    is not bounded at all. A request still running after the wait is left behind (a daemon
    thread, gone when this process exits) and counts as a failed check.
    """
    box: list[str | None] = []

    def work() -> None:
        box.append(_quiet(fetch or _fetch_latest))

    # daemon: a request that never comes back must not keep the process alive at exit either
    worker = threading.Thread(target=work, name=_WORKER, daemon=True)
    worker.start()
    worker.join(TOTAL_WAIT_SEC if total is None else total)
    return box[0] if box else None


def _load(path: Path) -> dict:
    """Return the cached record, or {} when there is none or it cannot be read.

    Only a regular file is opened and only its first bytes are read: something else at that path
    (a pipe would block the read, a device would never end) must not hang or exhaust a command
    that only wanted to mention a newer release."""
    try:
        if not path.is_file():
            return {}
        with open(path, "rb") as f:
            data = json.loads(f.read(_CACHE_READ_MAX))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict) -> bool:
    """Write the cache atomically (temp file + rename). Returns False when it could not be
    written (a full disk, a file another process holds on Windows); nothing is raised."""
    tmp = path.with_name(f".{_CACHE}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # The temp file can be busy too (Windows): then a few bytes are left behind.
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        return False
    return True


def _fresh(at: object, now: float) -> bool:
    """True when a check made at `at` still counts at `now`: a number, not in the future (a
    clock that went backwards), and less than a day old."""
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return False
    try:
        return 0 <= now - at < _CHECK_EVERY_SEC
    except OverflowError:       # an integer too large for the clock's arithmetic: not a time
        return False


def _checked(current: str, now: float | None) -> tuple[dict, str | None] | None:
    """Return (cache record, newer version or None), asking GitHub first when the cached answer
    is older than a day; None when the check is off, `current` is not a version, or the attempt
    could not be recorded."""
    mine = parse(current)
    if os.environ.get(OFF_ENV) or mine is None:
        return None
    now = time.time() if now is None else now
    path = paths.state_dir() / _CACHE
    cache = _load(path)
    if not _fresh(cache.get("checked_at"), now):
        # The attempt is recorded BEFORE GitHub is asked, and nothing is asked when it cannot be
        # recorded: a full disk then cannot turn every command into a request, and a second
        # launch started while the first is still asking finds the first one's record. What an
        # earlier check found is kept: when this check fails, and when the attempt cannot be
        # recorded at all (the stale record then stands as it is).
        known = _plain(cache.get("latest"))
        attempt = {"checked_at": now, "latest": known}
        if _save(path, attempt):
            attempt["latest"] = _fetch_bounded() or known
            _ = _save(path, attempt)    # a lost answer only means no news until tomorrow's check
            cache = attempt
    newest = parse(cache.get("latest"))
    newer = ".".join(str(n) for n in newest) if newest and newest > mine else None
    return cache, newer


def _quiet(fn: Callable, *args: object):
    """Return fn(*args), or None when it raises anything short of a cancel.

    WHY catch Exception here and nowhere else: this is the module's promise in one place. The
    file and network failures are already handled where they happen; what is left is the
    unforeseen (a state folder that cannot be named on this system raises a HarnessError, a
    cache edited by hand can overflow the clock arithmetic), and an optional notice must not
    turn that into a failed `fsoctl version` or a failed launch. A cancel (Ctrl-C, SIGTERM) is
    not an Exception and passes through.
    """
    try:
        return fn(*args)
    except Exception:
        return None


def latest(current: str, now: float | None = None) -> str | None:
    """Return the newest release's version when it is newer than `current`, else None.

    Receives this copy's version (cli.VERSION, passed in because cli imports this module) and
    the time (tests pass one). May wait for GitHub (TOTAL_WAIT_SEC at most). Never raises.
    """
    got = _quiet(_checked, current, now)
    return got[1] if got else None


def newest_release() -> str | None:
    """Ask GitHub now for the latest release ("X.Y.Z"), whatever the cache or the off switch
    says: for `fsoctl update` (selfupdate.py), where a person has asked. Waits ASKED_WAIT_SEC
    at most, with ASKED_STEP_SEC for each network step; None on any failure."""
    return _quiet(_fetch_bounded, ASKED_WAIT_SEC, lambda: _fetch_latest(ASKED_STEP_SEC))


def text(current: str, newest: str) -> str:
    """The one line shown, to a person or to an agent reading a launch reply. It says who acts on
    it: the guide tells agents the same, but an agent may never have loaded the guide."""
    return (f"fso-harness {newest} is available (this is {current}). For the person running the "
            "harness: `fsoctl update` in a terminal (README \"Updating\"). An agent reports this "
            "and does not update.")


def launch_notice(current: str, now: float | None = None) -> str | None:
    """Return the notice a launch should show, or None: a newer release exists and this check's
    notice has not been shown yet. May wait for GitHub, so `fsoctl launch` calls it BEFORE a
    session exists (a cancel during the wait then has nothing to leak). It does not record
    anything as shown: the caller does that with mark_shown once the reply is built.

    WHY once per check: a launch's warnings carry real alarms (a renderer that could not be
    confirmed, a lost game port); the same update line on every launch would teach readers to
    skip them. `fsoctl version` shows it every time (latest). Never raises.
    """
    got = _quiet(_checked, current, now)
    if not got or got[1] is None or got[0].get("shown_for") == got[0].get("checked_at"):
        return None
    return text(current, got[1])


def _mark() -> bool:
    """Record that the current check's notice was shown (file work only)."""
    path = paths.state_dir() / _CACHE
    cache = _load(path)
    return _save(path, {**cache, "shown_for": cache.get("checked_at")})


def mark_shown() -> bool:
    """Record that this check's launch notice was shown. Local file work only: no request is
    ever made here, so it is safe after a session is ready. Returns False when it could not be
    recorded; the caller then leaves the notice out, or every launch would repeat it. Never
    raises."""
    return bool(_quiet(_mark))
