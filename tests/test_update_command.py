"""`fsoctl update` (fsoctl/selfupdate.py) against real git repositories made in a temp folder.

"upstream" stands for the harness's GitHub repository: the verb's REPO_URL points at it, so the
fetch is a real `git fetch` of one tag, only local. GitHub's answer about the latest release is
replaced. No test here touches the network. CI runs this file on Linux, Windows and macOS.
"""
import argparse
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from fsoctl import cli, selfupdate
from fsoctl.errors import (EXIT_FAILED, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

REPO = Path(__file__).resolve().parents[1]
_IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(folder: Path, *args: str) -> str:
    """Run git in `folder` for a test's own setup and checks; returns its output."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | _IDENTITY
    done = subprocess.run(["git", "-C", str(folder), *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, (args, done.stdout, done.stderr)
    return done.stdout.strip()


def commit(folder: Path, name: str, text: str, message: str) -> None:
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")
    git(folder, "add", name)
    git(folder, "commit", "-q", "-m", message)


def words(path: Path) -> list[str]:
    """A file's content without line endings (a Windows checkout may turn LF into CRLF)."""
    return path.read_text(encoding="utf-8").split()


class World:
    """upstream (the harness's repository), a clone of it at "0.2.0", and what the verb sees."""
    def __init__(self, tmp_path: Path, monkeypatch):
        self.upstream = tmp_path / "upstream"
        self.clone = tmp_path / "clone"
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        commit(self.upstream, "f.txt", "one\n", "release 0.2.0")
        commit(self.upstream, "mcp/setup.sh", "pin 1\n", "setup")
        subprocess.run(["git", "clone", "-q", str(self.upstream), str(self.clone)], check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        self.asked = []             # every time "GitHub" was asked for the latest release
        self.latest = "0.3.0"
        self.sessions: list[list[str]] = []    # answers for successive active_units() calls
        monkeypatch.setattr(selfupdate, "REPO", self.clone)
        monkeypatch.setattr(selfupdate, "REPO_URL", str(self.upstream))
        monkeypatch.setattr(selfupdate, "VERSION", "0.2.0")
        monkeypatch.setattr(selfupdate.update, "newest_release",
                            lambda: self.asked.append(1) or self.latest)
        monkeypatch.setattr(selfupdate.scope, "active_units",
                            lambda: self.sessions.pop(0) if self.sessions else [])
        monkeypatch.setattr(selfupdate.platform, "NAME", "linux")

    def release(self, version: str, text: str = "two\n", annotated: bool = False) -> None:
        commit(self.upstream, "f.txt", text, f"release {version}")
        tag = ["tag", "-a", f"v{version}", "-m", version] if annotated else ["tag", f"v{version}"]
        git(self.upstream, *tag)

    def head(self) -> str:
        return git(self.clone, "rev-parse", "HEAD")

    def run(self, *flags: str) -> dict:
        return selfupdate._update(argparse.Namespace(yes="--yes" in flags))


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# ---- the update itself --------------------------------------------------------------------------

@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight-tag", "annotated-tag"])
def test_the_clone_is_fast_forwarded_to_the_release(world, annotated):
    world.release("0.3.0", annotated=annotated)
    commit(world.upstream, "f.txt", "past the release\n", "work after the release")
    before = world.head()
    r = world.run("--yes")
    assert r["updated"] is True and (r["from"], r["to"]) == ("0.2.0", "0.3.0")
    assert words(world.clone / "f.txt") == ["two"]           # the release, not the branch tip
    assert world.head() != before
    assert world.head() == git(world.upstream, "rev-parse", "v0.3.0^{commit}")
    assert git(world.clone, "tag") == ""                      # no tag is created in the clone
    assert r["mcp_setup"] is False
    assert not any("mcp/setup" in step for step in r["next"])
    assert any("restart" in step for step in r["next"])


def test_a_changed_mcp_setup_is_named_in_what_is_left_to_do(world):
    commit(world.upstream, "mcp/setup.sh", "pin 2\n", "new pin")
    world.release("0.3.0")
    r = world.run("--yes")
    assert r["mcp_setup"] is True
    assert any("mcp/setup.sh" in step and "changed" in step for step in r["next"])


def test_nothing_newer_changes_nothing_and_fetches_nothing(world, monkeypatch):
    world.latest = "0.2.0"
    called = []
    monkeypatch.setattr(selfupdate, "_fast_forward", lambda *a: called.append(a))
    before = world.head()
    assert world.run("--yes") == {"updated": False, "version": "0.2.0", "latest": "0.2.0"}
    assert called == [] and world.head() == before


def test_an_unknown_latest_release_is_a_failure_that_changes_nothing(world):
    world.latest = None
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and "nothing was changed" in e.value.hint
    assert world.head() == before


def test_a_release_the_repository_does_not_have_is_a_failure_that_changes_nothing(world):
    before = world.head()                                   # GitHub says 0.3.0; no such tag
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and "v0.3.0" in e.value.message
    assert world.head() == before


# ---- what git itself refuses or allows ----------------------------------------------------------

def test_a_local_edit_the_release_would_overwrite_stops_the_update(world):
    world.release("0.3.0")
    (world.clone / "f.txt").write_text("my own change\n", encoding="utf-8")
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and "git status" in e.value.hint
    assert world.head() == before and words(world.clone / "f.txt") == ["my", "own", "change"]


def test_a_local_edit_the_release_does_not_touch_is_carried_along(world):
    world.release("0.3.0")
    (world.clone / "mcp" / "setup.sh").write_text("my pin\n", encoding="utf-8")
    assert world.run("--yes")["updated"] is True
    assert words(world.clone / "f.txt") == ["two"]
    assert words(world.clone / "mcp" / "setup.sh") == ["my", "pin"]


def test_a_branch_with_commits_of_its_own_stops_the_update(world):
    world.release("0.3.0")
    commit(world.clone, "mine.txt", "x\n", "my own commit")
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and world.head() == before


def test_a_detached_head_is_moved_to_the_release(world):
    world.release("0.3.0")
    git(world.clone, "checkout", "-q", "--detach")
    assert world.run("--yes")["updated"] is True
    assert words(world.clone / "f.txt") == ["two"]


def test_a_git_worktree_counts_as_a_clone(world, tmp_path, monkeypatch):
    world.release("0.3.0")
    tree = tmp_path / "tree"
    git(world.clone, "worktree", "add", "-q", "--detach", str(tree))
    assert (tree / ".git").is_file()                         # a file there, not a folder
    monkeypatch.setattr(selfupdate, "REPO", tree)
    assert world.run("--yes")["updated"] is True and words(tree / "f.txt") == ["two"]


def test_git_variables_from_the_callers_environment_do_not_redirect_the_update(world, tmp_path,
                                                                             monkeypatch):
    world.release("0.3.0")
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert world.run("--yes")["updated"] is True
    assert words(world.clone / "f.txt") == ["two"] and not (other / "f.txt").exists()


# ---- refusals before anything is asked or fetched ----------------------------------------------

def _refused(world, code=EXIT_REFUSED, flags=("--yes",)) -> HarnessError:
    """Run the verb expecting a refusal that leaves the clone where it was; return the error."""
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run(*flags)
    assert e.value.code == code and world.head() == before
    return e.value


class _Stdin:
    """A stand-in for sys.stdin that is, or is not, a terminal."""
    def __init__(self, terminal: bool):
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal


def test_without_a_terminal_it_refuses_unless_yes_is_given(world, monkeypatch):
    world.release("0.3.0")
    monkeypatch.setattr(selfupdate.sys, "stdin", _Stdin(terminal=False))
    err = _refused(world, flags=())
    assert "--yes" in err.hint and world.asked == []         # GitHub was not even asked


def test_at_a_terminal_it_runs_without_the_flag(world, monkeypatch):
    world.release("0.3.0")
    monkeypatch.setattr(selfupdate.sys, "stdin", _Stdin(terminal=True))
    assert world.run()["updated"] is True


def test_a_missing_stdin_is_not_a_terminal(world, monkeypatch):
    monkeypatch.setattr(selfupdate.sys, "stdin", None)       # pythonw, some service launchers
    _refused(world, flags=())


def test_running_sessions_stop_it_before_anything_is_asked(world):
    world.release("0.3.0")
    world.sessions = [["fso-harness-s1a2b3c4d.scope"]]
    err = _refused(world)
    assert "s1a2b3c4d" in err.hint and world.asked == []


def test_a_session_that_starts_during_the_fetch_stops_the_merge(world):
    world.release("0.3.0")
    world.sessions = [[], ["fso-harness-s1a2b3c4d.scope"]]   # none at first, one after the fetch
    _refused(world)
    assert world.asked == [1] and words(world.clone / "f.txt") == ["one"]


def test_a_copy_that_is_not_a_clone_is_refused(world, tmp_path, monkeypatch):
    plain = tmp_path / "installed-copy"
    plain.mkdir()
    monkeypatch.setattr(selfupdate, "REPO", plain)
    called = []
    monkeypatch.setattr(selfupdate, "_git", lambda *a, **k: called.append(a))
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_REFUSED and "not a git clone" in e.value.message
    assert called == [] and world.asked == []


def test_macos_is_refused_by_name(world, monkeypatch):
    monkeypatch.setattr(selfupdate.platform, "NAME", "macos")
    err = _refused(world)
    assert "macos" in err.message and world.asked == []


def test_git_missing_is_a_usage_error(world, monkeypatch):
    monkeypatch.setattr(selfupdate.programs, "find", lambda name: None)
    assert "git was not found" in _refused(world, EXIT_USAGE).message


# ---- how git is run -----------------------------------------------------------------------------

def test_git_gets_no_stdin_no_prompts_and_a_timeout(world, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, **kw)
        return subprocess.CompletedProcess(argv, 0, "abc\n", "")
    monkeypatch.setattr(selfupdate.subprocess, "run", fake_run)
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    assert selfupdate._head("/usr/bin/git") == "abc"
    assert seen["argv"][:3] == ["/usr/bin/git", "-C", str(world.clone)]
    assert seen["stdin"] is subprocess.DEVNULL and seen["timeout"] == selfupdate._LOCAL_TIMEOUT_SEC
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and "GIT_DIR" not in seen["env"]


def test_a_git_that_does_not_finish_is_a_timeout(world, monkeypatch):
    def hangs(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(selfupdate.subprocess, "run", hangs)
    with pytest.raises(HarnessError) as e:
        selfupdate._git("git", "fetch")
    assert e.value.code == EXIT_TIMEOUT and "git status" in e.value.hint


def test_the_fetch_takes_one_tag_from_the_harness_address_and_nothing_else(world, monkeypatch):
    world.release("0.3.0")
    calls = []
    real = selfupdate._git
    monkeypatch.setattr(selfupdate, "_git",
                        lambda git_path, *a, **k: calls.append(a) or real(git_path, *a, **k))
    world.run("--yes")
    fetch = next(a for a in calls if a[0] == "fetch")
    assert fetch == ("fetch", "--no-tags", str(world.upstream), "refs/tags/v0.3.0")
    assert next(a for a in calls if a[0] == "merge") == ("merge", "--ff-only", "FETCH_HEAD")


def test_nothing_after_the_merge_can_turn_the_update_into_a_failure(world, monkeypatch):
    world.release("0.3.0")
    real = selfupdate._git

    def breaks_after_merge(git_path, *a, **k):
        done = real(git_path, *a, **k)
        if a[0] == "merge":
            monkeypatch.setattr(selfupdate, "_git", _raises)
        return done

    def _raises(*a, **k):
        raise HarnessError(EXIT_TIMEOUT, "git did not finish", "x")
    monkeypatch.setattr(selfupdate, "_git", breaks_after_merge)
    r = world.run("--yes")
    assert r["updated"] is True and r["mcp_setup"] is None
    assert any("may have changed" in step for step in r["next"])
    assert words(world.clone / "f.txt") == ["two"]


# ---- where it is, and is not, offered -----------------------------------------------------------

def test_update_is_a_command_line_verb_and_not_an_mcp_tool():
    cli._load_verb_modules()
    assert "update" in cli.VERBS
    server = (REPO / "mcp" / "server.py").read_text(encoding="utf-8")
    assert "def update(" not in server and '"update"' not in server


def test_the_real_address_is_the_repository_the_notice_asks_about():
    assert selfupdate.REPO_URL == "https://github.com/dustinspace217/fso-harness.git"
    assert "/repos/dustinspace217/fso-harness/" in selfupdate.update.RELEASES_URL
