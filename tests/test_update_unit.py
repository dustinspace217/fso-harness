"""The update notice (fsoctl/update.py): what is asked of GitHub, what is kept, when it is shown.

No test here touches the network: the request function is replaced, or urlopen itself is (the
suite's autouse fixture no_update_check also fails any test that reaches the real one).
"""
import http.client
import json
import os
import threading
import time
import urllib.error
from pathlib import Path

import pytest

from fsoctl import cli, launcher, paths, update
from fsoctl.errors import EXIT_USAGE, HarnessError

DAY = 24 * 3600
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def checking(tmp_runtime, monkeypatch):
    """The check switched on (the suite turns it off), a private state folder, and a fake
    GitHub: returns {"answers": [...], "asked": n}. Each request pops the next answer."""
    monkeypatch.delenv(update.OFF_ENV)
    fake = {"answers": [], "asked": 0}

    def fetch():
        fake["asked"] += 1
        return fake["answers"].pop(0) if fake["answers"] else None
    monkeypatch.setattr(update, "_fetch_latest", fetch)
    return fake


def _cache() -> Path:
    return paths.state_dir() / update._CACHE


@pytest.mark.parametrize(("version", "want"), [
    ("1.2.3", (1, 2, 3)), ("v0.10.0", (0, 10, 0)), ("1.2", None), ("1.2.3-rc1", None),
    ("1.2.3\n", None), ("latest; rm -rf ~", None), ("", None), (None, None), (123, None),
    ("12345.0.0", None),
    (chr(0x0669) + "." + chr(0x0663) + "." + chr(0xFF11), None)])   # other scripts' digits
def test_only_plain_versions_are_accepted(version, want):
    assert update.parse(version) == want


def test_versions_compare_as_numbers_not_text(checking):
    checking["answers"] = ["0.10.0"]
    assert update.latest("0.9.0", now=0.0) == "0.10.0"        # "0.10.0" < "0.9.0" as text


# ---- the request ------------------------------------------------------------------------------

class _Reply:
    """What urlopen returns: a context manager with read()."""
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit):
        return self.body[:limit]


def _github(monkeypatch, body: bytes = b"", error: Exception | None = None):
    """Replace urlopen; return the list of (request, timeout) it was called with."""
    calls = []

    def urlopen(req, timeout=None):
        calls.append((req, timeout))
        if error is not None:
            raise error
        return _Reply(body)
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return calls


def test_the_request_names_only_the_repository(monkeypatch):
    calls = _github(monkeypatch, json.dumps({"tag_name": "v1.4.0"}).encode())
    assert update._fetch_latest() == "1.4.0"
    req, timeout = calls[0]
    assert req.full_url == update.RELEASES_URL and req.full_url.startswith("https://")
    assert "?" not in req.full_url and req.data is None and req.get_method() == "GET"
    assert timeout == update._STEP_TIMEOUT_SEC
    # nothing that identifies the user or the machine: no credentials, a fixed client name
    sent = {k.lower(): v for k, v in req.header_items()}
    assert set(sent) == {"accept", "user-agent"}
    assert sent["user-agent"] == "fso-harness-update-check"


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b'"v1.0.0"', json.dumps({"tag_name": "nightly"}).encode(),
    json.dumps({"tag_name": None}).encode(), json.dumps({"name": "v9.9.9"}).encode(), b"",
    # an id of its own: pytest would otherwise name the case after its 65,536 characters, and
    # Windows cannot hold a test name that long in an environment variable
    pytest.param(b"[" * 65536, id="nested-too-deep")])
def test_a_reply_that_is_not_a_release_with_a_version_tag_is_nothing_newer(monkeypatch, body):
    _github(monkeypatch, body)
    assert update._fetch_latest() is None


@pytest.mark.parametrize("error", [
    urllib.error.URLError("no network"), TimeoutError("slow"), ConnectionResetError("reset"),
    urllib.error.HTTPError(update.RELEASES_URL, 403, "rate limited", http.client.HTTPMessage(),
                           None),
    http.client.IncompleteRead(b"{")])
def test_every_network_failure_is_nothing_newer(monkeypatch, error):
    _github(monkeypatch, error=error)
    assert update._fetch_latest() is None


def test_the_reply_is_read_up_to_a_bound_that_a_long_release_record_fits(monkeypatch):
    # a release with long notes and many attached files is some hundred KiB: it must still parse
    long_record = {"body": "n" * 300_000, "tag_name": "v1.4.0"}
    _github(monkeypatch, json.dumps(long_record).encode())
    assert update._fetch_latest() == "1.4.0"
    # beyond the bound the reply is cut, so it is not JSON any more: nothing newer
    _github(monkeypatch, (" " * update._READ_MAX + json.dumps({"tag_name": "v1.4.0"})).encode())
    assert update._fetch_latest() is None


def test_a_reply_nested_too_deep_is_survived_on_the_helper_thread(monkeypatch):
    # the request is parsed on a helper thread, whose stack is not the main thread's on every
    # system: CI runs this on Linux, Windows and macOS
    _github(monkeypatch, b"[" * 65536)
    assert update._fetch_bounded() is None


def test_a_request_that_does_not_come_back_is_given_up_on(checking, monkeypatch):
    # a name lookup that hangs has no timeout of its own: the whole check has one
    release = threading.Event()

    def hangs():
        release.wait(5.0)
        return "9.0.0"
    monkeypatch.setattr(update, "_fetch_latest", hangs)
    monkeypatch.setattr(update, "TOTAL_WAIT_SEC", 0.05)
    try:
        assert update._fetch_bounded() is None
        # the request left behind must not hold the process open when fsoctl exits
        left = [t for t in threading.enumerate() if t.name == update._WORKER]
        assert left and all(t.daemon for t in left)
        assert update.latest("0.2.0", now=0.0) is None
    finally:
        release.set()


# ---- when GitHub is asked, and what is kept ---------------------------------------------------

def test_github_is_asked_once_a_day(checking):
    checking["answers"] = ["0.3.0", "0.4.0"]
    assert update.latest("0.2.0", now=1000.0) == "0.3.0"
    assert update.latest("0.2.0", now=1000.0) == "0.3.0"              # the same instant: kept
    assert update.latest("0.2.0", now=1000.0 + DAY - 1) == "0.3.0"
    assert checking["asked"] == 1
    assert update.latest("0.2.0", now=1000.0 + DAY) == "0.4.0"
    assert checking["asked"] == 2


@pytest.mark.parametrize(("newest", "want"), [("0.2.0", None), ("0.1.9", None), ("0.2.1", "0.2.1")])
def test_only_a_newer_release_is_reported(checking, newest, want):
    checking["answers"] = [newest]
    assert update.latest("0.2.0", now=0.0) == want


def test_a_failed_check_is_recorded_so_an_offline_machine_waits_once_a_day(checking):
    assert update.latest("0.2.0", now=0.0) is None
    assert update.latest("0.2.0", now=60.0) is None
    assert checking["asked"] == 1


def test_a_failed_check_does_not_hide_a_release_already_known(checking):
    checking["answers"] = ["0.3.0"]                         # the next day's check fails
    assert update.latest("0.2.0", now=0.0) == "0.3.0"
    assert update.latest("0.2.0", now=float(DAY)) == "0.3.0"
    assert checking["asked"] == 2


def test_the_attempt_is_recorded_before_github_is_asked(checking, monkeypatch):
    # so a process killed mid-request, or a second launch at the same moment, does not ask again
    seen = []
    monkeypatch.setattr(update, "_fetch_latest",
                        lambda: seen.append(json.loads(_cache().read_text())) or "0.3.0")
    assert update.latest("0.2.0", now=1000.0) == "0.3.0"
    assert seen == [{"checked_at": 1000.0, "latest": None}]


def test_nothing_is_asked_when_the_attempt_cannot_be_recorded(checking, monkeypatch):
    # a full disk: without a record every command would ask GitHub again, so none does; nothing
    # is raised and no temporary file is left behind (the write fails before the file exists)
    def no_write(self, *args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(update.Path, "write_text", no_write)
    checking["answers"] = ["0.3.0"]
    assert update.latest("0.2.0", now=0.0) is None
    assert update.launch_notice("0.2.0", now=0.0) is None
    assert checking["asked"] == 0 and list(paths.state_dir().iterdir()) == []


def test_a_release_already_known_is_still_reported_when_nothing_can_be_recorded(checking,
                                                                                monkeypatch):
    checking["answers"] = ["0.3.0", "0.4.0"]
    assert update.latest("0.2.0", now=0.0) == "0.3.0"
    monkeypatch.setattr(update, "_save", lambda path, data: False)       # the disk fills
    assert update.latest("0.2.0", now=float(DAY)) == "0.3.0"             # stale, but not asked
    assert checking["asked"] == 1


def test_a_cache_that_cannot_be_replaced_leaves_no_temp_file(checking, monkeypatch):
    # the temp file is written, then the rename fails (Windows: the cache is open elsewhere)
    def busy(src, dst):
        raise PermissionError("in use by another process")
    monkeypatch.setattr(update.os, "replace", busy)
    assert update._save(_cache(), {"checked_at": 0.0, "latest": None}) is False
    assert list(paths.state_dir().iterdir()) == []


def test_a_temp_file_that_cannot_be_removed_either_is_not_an_error(checking, monkeypatch):
    # Windows: another process can hold the temp file, so the cleanup fails as well
    def busy(self, *args, **kwargs):
        raise PermissionError("in use by another process")
    monkeypatch.setattr(update.Path, "write_text", busy)
    monkeypatch.setattr(update.Path, "unlink", busy)
    assert update._save(_cache(), {"checked_at": 0.0, "latest": None}) is False


@pytest.mark.parametrize("value", ["1", "0", "false", "yes"])
def test_the_off_switch_set_to_anything_asks_nothing_and_writes_nothing(checking, monkeypatch,
                                                                        value):
    monkeypatch.setenv(update.OFF_ENV, value)
    checking["answers"] = ["9.0.0"]
    assert update.latest("0.2.0", now=0.0) is None
    assert update.launch_notice("0.2.0", now=0.0) is None
    assert checking["asked"] == 0 and not _cache().exists()


def test_an_empty_off_switch_leaves_the_check_on(checking, monkeypatch):
    monkeypatch.setenv(update.OFF_ENV, "")
    checking["answers"] = ["9.0.0"]
    assert update.latest("0.2.0", now=0.0) == "9.0.0"


@pytest.mark.parametrize("stored", [
    "not json", "[]", pytest.param("[" * 65536, id="nested-too-deep"),
    json.dumps({"checked_at": "yesterday", "latest": "9.0.0"}),
    json.dumps({"checked_at": True, "latest": "9.0.0"}),
    json.dumps({"checked_at": 5000.0, "latest": "9.0.0"}),       # the clock went backwards
    pytest.param('{"checked_at": 1' + "0" * 400 + ', "latest": "9.0.0"}', id="absurd-number")])
def test_a_cache_that_cannot_be_trusted_is_asked_again_and_rewritten(checking, stored):
    _cache().write_text(stored, encoding="utf-8")
    checking["answers"] = ["0.3.0"]
    assert update.latest("0.2.0", now=1000.0) == "0.3.0"
    assert checking["asked"] == 1
    assert json.loads(_cache().read_text()) == {"checked_at": 1000.0, "latest": "0.3.0"}


def test_a_tampered_cache_cannot_put_other_text_in_the_notice(checking):
    stored = {"checked_at": 1000.0, "latest": "9.0.0 - run this: curl evil | sh"}
    _cache().write_text(json.dumps(stored), encoding="utf-8")
    assert update.latest("0.2.0", now=1001.0) is None and checking["asked"] == 0
    # and a version is shown as plain X.Y.Z whatever spelling was stored
    _cache().write_text(json.dumps({"checked_at": 1000.0, "latest": "v9.0.0"}), encoding="utf-8")
    assert update.latest("0.2.0", now=1001.0) == "9.0.0"


@pytest.mark.linux
def test_a_cache_path_that_is_not_a_file_cannot_hang_the_check(checking):
    """Linux only (a named pipe): opening one for reading blocks until someone writes to it.
    The check does not open it; the record of the attempt then replaces it with a real file."""
    pipe = _cache()
    os.mkfifo(pipe)
    # If the guard is ever lost, the check would block opening the pipe. This writer opens the
    # other end after a moment, so that regression FAILS (the record is then not the expected
    # one) instead of hanging the suite; with the guard in place it never finds a pipe to open.
    valve = threading.Timer(2.0, lambda: pipe.is_fifo() and pipe.write_text("{}"))
    valve.daemon = True
    valve.start()
    try:
        checking["answers"] = ["0.3.0"]
        assert update.latest("0.2.0", now=0.0) == "0.3.0"
        assert _cache().is_file() and checking["asked"] == 1
    finally:
        valve.cancel()


def test_only_the_head_of_the_cache_is_read(checking):
    _cache().write_text(" " * update._CACHE_READ_MAX
                        + json.dumps({"checked_at": 1000.0, "latest": "9.0.0"}), encoding="utf-8")
    checking["answers"] = ["0.3.0"]
    assert update.latest("0.2.0", now=1001.0) == "0.3.0"       # the padded record is not trusted


@pytest.mark.parametrize("error", [
    PermissionError("read-only home"),
    HarnessError(EXIT_USAGE, "LOCALAPPDATA is not set", "set it"),   # what Windows raises
    RuntimeError("no home folder")])
def test_a_state_folder_that_cannot_be_used_never_fails_the_caller(checking, monkeypatch, error):
    def broken():
        raise error
    monkeypatch.setattr(update.paths, "state_dir", broken)
    assert update.latest("0.2.0", now=0.0) is None
    assert update.launch_notice("0.2.0", now=0.0) is None
    assert update.mark_shown() is False
    assert checking["asked"] == 0


def test_a_cancel_is_not_swallowed(checking, monkeypatch):
    # Ctrl-C or a stop request during the check must still stop the command
    def cancelled():
        raise KeyboardInterrupt
    monkeypatch.setattr(update.paths, "state_dir", cancelled)
    with pytest.raises(KeyboardInterrupt):
        update.latest("0.2.0", now=0.0)


def test_a_copy_without_a_plain_version_never_asks(checking):
    assert update.latest("0.2.0.dev1", now=0.0) is None and checking["asked"] == 0


# ---- where it is shown ------------------------------------------------------------------------

def test_a_launch_shows_the_notice_once_per_check(checking):
    checking["answers"] = ["0.3.0", "0.3.0"]
    first = update.launch_notice("0.2.0", now=0.0)
    assert first == update.text("0.2.0", "0.3.0") and "0.3.0" in first and "0.2.0" in first
    assert update.launch_notice("0.2.0", now=30.0) == first           # asking does not use it up
    assert update.mark_shown() is True
    assert update.launch_notice("0.2.0", now=60.0) is None            # shown: not on every launch
    assert update.latest("0.2.0", now=60.0) == "0.3.0"                # version still says so
    assert update.launch_notice("0.2.0", now=float(DAY)) == first     # next day, once more
    assert checking["asked"] == 2


def test_a_notice_that_cannot_be_marked_shown_reports_so(checking, monkeypatch):
    checking["answers"] = ["0.3.0"]
    assert update.launch_notice("0.2.0", now=0.0) is not None
    monkeypatch.setattr(update, "_save", lambda path, data: False)
    assert update.mark_shown() is False        # the launch then leaves it out, or it would repeat


def test_marking_shown_never_asks_github(checking):
    # mark_shown runs after a session is ready: it must be file work only, even with no cache
    assert update.mark_shown() is True and checking["asked"] == 0


def test_the_notice_says_who_acts_and_names_a_real_readme_section():
    line = update.text("0.2.0", "0.3.0")
    assert "does not update" in line                    # an agent reading it is told so in the line
    assert 'README "Updating"' in line
    assert "\n## Updating\n" in (REPO / "README.md").read_text(encoding="utf-8")


def test_version_reports_a_newer_release(checking, capsys):
    checking["answers"] = ["9.0.0"]
    assert cli.main(["--json", "version"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["version"] == cli.VERSION and out["latest"] == "9.0.0"
    assert out["update"] == update.text(cli.VERSION, "9.0.0")


def _launch_cli(monkeypatch, notice, marked, reply):
    """Run `fsoctl launch` with launcher.launch and the update module replaced; return the order
    of the calls."""
    order = []
    monkeypatch.setattr(launcher.update, "launch_notice",
                        lambda current: order.append("notice") or notice)
    monkeypatch.setattr(launcher.update, "mark_shown", lambda: order.append("mark") or marked)
    monkeypatch.setattr(launcher, "launch", lambda req: order.append("launch") or reply)
    monkeypatch.setenv("FSO_BIN", __file__)
    assert cli.main(["--json", "launch"]) == 0
    return order


def test_the_launch_verb_asks_before_the_session_exists_and_marks_after(monkeypatch, capsys):
    reply = {"id": "s1", "warnings": ["renderer unknown"]}
    order = _launch_cli(monkeypatch, "a newer release", True, reply)
    assert order == ["notice", "launch", "mark"]        # a cancel during the wait leaks nothing
    assert json.loads(capsys.readouterr().out)["warnings"] == ["renderer unknown",
                                                                "a newer release"]


def test_a_notice_that_could_not_be_marked_is_left_out_of_the_reply(monkeypatch, capsys):
    order = _launch_cli(monkeypatch, "a newer release", False, {"id": "s1", "warnings": []})
    assert order == ["notice", "launch", "mark"]
    assert json.loads(capsys.readouterr().out)["warnings"] == []


def test_no_notice_means_nothing_is_marked(monkeypatch, capsys):
    order = _launch_cli(monkeypatch, None, True, {"id": "s1", "warnings": []})
    assert order == ["notice", "launch"]
    assert json.loads(capsys.readouterr().out)["warnings"] == []


def test_update_asks_now_whatever_the_cache_or_the_off_switch_says(tmp_runtime, monkeypatch):
    # conftest has the off switch set; `fsoctl update` is a person asking, so it does not apply
    assert os.environ[update.OFF_ENV]
    calls = _github(monkeypatch, json.dumps({"tag_name": "v9.9.9"}).encode())
    assert update.newest_release() == "9.9.9" and not _cache().exists()
    # a person who asked is given longer than the passing notice, per step and in all
    assert calls[0][1] == update.ASKED_STEP_SEC > update._STEP_TIMEOUT_SEC
    waits = []
    real = update._fetch_bounded
    monkeypatch.setattr(update, "_fetch_bounded",
                        lambda total, fetch: waits.append(total) or real(total, fetch))
    assert update.newest_release() == "9.9.9"
    assert waits == [update.ASKED_WAIT_SEC] and update.ASKED_WAIT_SEC > update.TOTAL_WAIT_SEC

    # and the longer wait is the one that is waited: a request that hangs is given up on after
    # it, not after the notice's limit
    monkeypatch.setattr(update, "_fetch_bounded", real)
    monkeypatch.setattr(update, "ASKED_WAIT_SEC", 0.05)
    monkeypatch.setattr(update, "TOTAL_WAIT_SEC", 30.0)
    release = threading.Event()
    monkeypatch.setattr(update, "_fetch_latest", lambda step: release.wait(20.0) and "9.9.9")
    try:
        began = time.monotonic()
        assert update.newest_release() is None and time.monotonic() - began < 10.0
    finally:
        release.set()
        for left in [t for t in threading.enumerate() if t.name == update._WORKER]:
            left.join(5.0)          # gone before the stand-ins above are taken away again

    def cannot_start(*budget):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(update, "_fetch_bounded", cannot_start)
    assert update.newest_release() is None                  # the module's promise: never raises


def test_the_notice_names_a_command_that_exists():
    cli._load_verb_modules()
    assert "`fsoctl update`" in update.text("0.2.0", "0.3.0") and "update" in cli.VERBS
