"""Tell the user when a newer harness release exists. It never installs anything.

At most once a day, one HTTPS request asks GitHub for the latest release tag of the harness
repository. The request carries no credentials and no parameters: nothing about the user, the
machine or the session is sent. The answer is kept in the state folder, so a machine that is
offline waits for the timeout at most once a day. FSO_HARNESS_NO_UPDATE_CHECK=1 turns the check
off altogether.

WHY a notice and not an updater (owner, 2026-12-06: "Notification, not silent update"): the
harness starts engines, runs Lua and is driven by agents. Code that installed itself would let
whoever can push to the repository run code on every user's machine, and replacing the code
under a running session breaks that session. So this module only reads one tag name and
compares two version numbers; installing stays a person's decision (README "Updating").
"""
import http.client
import json
import os
import re
import secrets
import time
import urllib.request
from pathlib import Path

from . import paths

RELEASES_URL = "https://api.github.com/repos/dustinspace217/fso-harness/releases/latest"
OFF_ENV = "FSO_HARNESS_NO_UPDATE_CHECK"
_CHECK_EVERY_SEC = 24 * 3600     # how long one answer (or one failure) is kept
_TIMEOUT_SEC = 2.0               # the longest a check may hold up `fsoctl version` or a launch
_READ_MAX = 65536                # bytes of the reply read at most (a release record is a few KiB)
_CACHE = "update-check.json"
# The only shape of version this module accepts, from the network or from the caller: the tag
# name is the one thing read from GitHub's reply, and it ends up in a message shown to the user.
_VERSION = re.compile(r"v?(\d{1,4})\.(\d{1,4})\.(\d{1,4})")


def parse(version: object) -> tuple[int, int, int] | None:
    """Return (major, minor, patch) for "X.Y.Z" or "vX.Y.Z", else None."""
    m = _VERSION.fullmatch(version) if isinstance(version, str) else None
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _fetch_latest() -> str | None:
    """Ask GitHub for the latest release and return its version as "X.Y.Z", or None.

    None covers every way this can fail (offline, a timeout, a rate limit, a reply that is not
    the expected JSON, a tag that is not a version): a failed check must look exactly like
    "nothing newer", never like an error of the command that asked.
    """
    req = urllib.request.Request(RELEASES_URL, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "fso-harness-update-check"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SEC) as resp:
            data = json.loads(resp.read(_READ_MAX))
    except (OSError, ValueError, http.client.HTTPException):
        # OSError: no network, DNS, TLS, a timeout, an HTTP error status (urllib's errors are
        # OSErrors). ValueError: not JSON. HTTPException: a reply cut off mid-way.
        return None
    got = parse(data.get("tag_name")) if isinstance(data, dict) else None
    return ".".join(str(n) for n in got) if got else None


def _load(path: Path) -> dict:
    """Return the cached answer, or {} when there is none or it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, data: dict) -> None:
    """Write the cache atomically (temp file + rename); a failure only loses the cache."""
    tmp = path.with_name(f".{_CACHE}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)


def _fresh(at: object, now: float) -> bool:
    """True when a check made at `at` still counts at `now`: a number, not in the future (a
    clock that went backwards), and less than a day old."""
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return False
    return 0 <= now - at < _CHECK_EVERY_SEC


def _checked(current: str, now: float | None) -> tuple[Path, dict, str | None] | None:
    """Return (cache path, cache, newer version or None), asking GitHub first when the cached
    answer is older than a day; None when the check is off, `current` is not a version, or the
    state folder cannot be used."""
    mine = parse(current)
    if os.environ.get(OFF_ENV) or mine is None:
        return None
    now = time.time() if now is None else now
    try:
        path = paths.state_dir() / _CACHE
    except OSError:
        return None
    cache = _load(path)
    if not _fresh(cache.get("checked_at"), now):
        # A failed check is stored like an answer, so the timeout is paid at most once a day.
        cache = {"checked_at": now, "latest": _fetch_latest()}
        _save(path, cache)
    newest = parse(cache.get("latest"))
    return path, cache, cache["latest"] if newest and newest > mine else None


def latest(current: str, now: float | None = None) -> str | None:
    """Return the newest release's version when it is newer than `current`, else None.

    Receives this copy's version (cli.VERSION, passed in because cli imports this module) and
    the time (tests pass one). Never raises.
    """
    got = _checked(current, now)
    return got[2] if got else None


def text(current: str, newest: str) -> str:
    """The one line shown to the user."""
    return (f"fso-harness {newest} is available (this is {current}); README \"Updating\" says "
            "how to update")


def launch_notice(current: str, now: float | None = None) -> str | None:
    """Return the notice for a launch reply, once per check period, else None.

    WHY once: a launch's warnings carry real alarms (a renderer that could not be confirmed, a
    lost game port); the same update line on every launch would teach readers to skip them.
    `fsoctl version` shows it every time (latest).
    """
    got = _checked(current, now)
    if got is None:
        return None
    path, cache, newest = got
    if newest is None or cache.get("shown_for") == cache.get("checked_at"):
        return None
    _save(path, {**cache, "shown_for": cache.get("checked_at")})
    return text(current, newest)
