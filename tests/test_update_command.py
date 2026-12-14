"""`fsoctl update` (fsoctl/selfupdate.py) against real git repositories made in a temp folder.

"upstream" stands for the harness's GitHub repository: the verb's REPO_URL points at it, so the
fetch is a real `git fetch` of one tag, only local. GitHub's answer about the latest release is
replaced. No test here touches the network. CI runs this file on Linux and Windows as gates and
on macOS in the census job when that is run by hand (tests.yml).
"""
import argparse
import builtins
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fsoctl import cli, selfupdate
from fsoctl.errors import (EXIT_FAILED, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError)
from fsoctl.platform import programs

# Skipped where git is missing, by the lookup the verb itself uses; never on CI, where a runner
# without git must fail this file and not pass it by skipping.
pytestmark = pytest.mark.skipif(programs.find("git") is None and not os.environ.get("CI"),
                                reason="git is not installed")

REPO = Path(__file__).resolve().parents[1]
_REAL_URL, _REAL_REPO = selfupdate.REPO_URL, selfupdate.REPO     # before any test replaces them
_IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def git(folder: Path, *args: str, expect: int = 0) -> str:
    """Run git in `folder` for a test's own setup and checks; returns its output. `expect` is the
    exit code the step must end with."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") or k == "GIT_CONFIG_GLOBAL"} | _IDENTITY
    # signing off: a contributor's commit.gpgsign would make every commit here call gpg. The
    # rest of the machine's git configuration stays, as it does for the code under test.
    done = subprocess.run(["git", "-C", str(folder), "-c", "commit.gpgsign=false",
                           "-c", "tag.gpgsign=false", *args], env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                          check=False)
    assert done.returncode == expect, (args, done.stdout, done.stderr)
    return done.stdout.strip()


def commit(folder: Path, name: str, text: str, message: str) -> None:
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")
    git(folder, "add", name)
    git(folder, "commit", "-q", "-m", message)


def words(path: Path) -> list[str]:
    """A file's content without line endings (a Windows checkout may turn LF into CRLF)."""
    return path.read_text(encoding="utf-8").split()


def _no_harness_import_after_the_merge(monkeypatch) -> list:
    """Make any `import` statement of the harness's own modules fail the test once git has run
    the merge: the files on disk are the new release by then. Returns the list that becomes
    non-empty at that moment. (Import statements only; nothing in the verb loads modules by
    name.)"""
    merged: list[int] = []
    real_run, real_import = subprocess.run, builtins.__import__

    def run(argv, **kw):
        done = real_run(argv, **kw)
        if "merge" in argv:
            merged.append(1)
        return done

    def guarded_import(name, scope=None, local=None, fromlist=(), level=0):
        package = (scope or {}).get("__package__") or ""
        if merged and (name.split(".")[0] == "fsoctl" or (level and package.startswith("fsoctl"))):
            raise AssertionError(f"imported {name!r} from {package!r} after the merge")
        return real_import(name, scope, local, fromlist, level)
    monkeypatch.setattr(selfupdate.subprocess, "run", run)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    return merged


class World:
    """upstream (the harness's repository), a clone of it at "0.2.0", and what the verb sees."""
    def __init__(self, tmp_path: Path, monkeypatch):
        self.upstream = tmp_path / "upstream"
        self.clone = tmp_path / "clone"
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        commit(self.upstream, "f.txt", "one\n", "release 0.2.0")
        commit(self.upstream, "mcp/setup.sh", "pin 1\n", "setup")
        git(tmp_path, "clone", "-q", str(self.upstream), str(self.clone))
        self.asked = []             # every time "GitHub" was asked for the latest release
        self.latest = "0.3.0"
        self.sessions: list[list[str]] = []    # answers for successive active_units() calls
        monkeypatch.setattr(selfupdate, "REPO", self.clone)
        monkeypatch.setattr(selfupdate, "REPO_URL", str(self.upstream))
        monkeypatch.setattr(selfupdate, "VERSION", "0.2.0")
        monkeypatch.setattr(selfupdate.update, "newest_release",
                            lambda: self.asked.append(1) or self.latest)
        monkeypatch.setattr(selfupdate.scope, "active_units", self._active_units)
        monkeypatch.setattr(selfupdate.platform, "NAME", "linux")

    def _active_units(self) -> list[str]:
        """The next answer in self.sessions (a list, or a function to run at that moment)."""
        answer = self.sessions.pop(0) if self.sessions else []
        return answer() if callable(answer) else answer

    def release(self, version: str, text: str = "two\n", annotated: bool = False) -> None:
        commit(self.upstream, "f.txt", text, f"release {version}")
        tag = ["tag", "-a", f"v{version}", "-m", version] if annotated else ["tag", f"v{version}"]
        git(self.upstream, *tag)

    def head(self) -> str:
        return git(self.clone, "rev-parse", "HEAD")

    def run(self, *flags: str) -> dict:
        return selfupdate._update(argparse.Namespace(yes="--yes" in flags))


@pytest.fixture(autouse=True)
def no_real_repository(tmp_path, monkeypatch):
    """A test that runs the verb without `world` must reach neither GitHub nor this checkout,
    and no test here runs under the developer's own git settings: an empty file stands in for
    their global configuration (hooks, signing, auto-stash), for the tests' git and the verb's
    alike (git 2.32 and newer read the variable; under an older git their settings still
    apply). A test that wants a setting puts it in its clone. The system's configuration stays
    (Windows' line-ending default is part of what these tests should meet)."""
    monkeypatch.setattr(selfupdate, "REPO", tmp_path / "no-clone")
    monkeypatch.setattr(selfupdate, "REPO_URL", str(tmp_path / "no-upstream"))
    (tmp_path / "gitconfig").write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))     # git 2.32 and newer
    for carrier in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(carrier, raising=False)      # the verb's git would inherit these


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# ---- the update itself --------------------------------------------------------------------------

@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight-tag", "annotated-tag"])
def test_the_clone_is_fast_forwarded_to_the_release(world, monkeypatch, annotated):
    world.release("0.3.0", annotated=annotated)
    commit(world.upstream, "f.txt", "past the release\n", "work after the release")
    git(world.clone, "remote", "remove", "origin")           # the address is the verb's own
    git(world.clone, "tag", "v0.3.0")                        # a local tag that happens to match
    before = world.head()
    merged = _no_harness_import_after_the_merge(monkeypatch)
    r = world.run("--yes")
    assert merged
    assert r["updated"] is True and (r["from"], r["to"]) == ("0.2.0", "0.3.0")
    assert words(world.clone / "f.txt") == ["two"]           # the release, not the branch tip
    assert world.head() != before
    assert world.head() == git(world.upstream, "rev-parse", "v0.3.0^{commit}")
    # no tag is created in the clone, and the user's own is left where it was
    assert git(world.clone, "tag") == "v0.3.0" and git(world.clone, "rev-parse", "v0.3.0") == before
    assert r["mcp_setup"] is False and r["clone"] == str(world.clone)
    assert "mcp/setup" not in r["next"] and r["next"].startswith("\n  - restart")
    assert "person" in r["next_is_for"]


@pytest.mark.parametrize("script", selfupdate._SETUP_FILES)
def test_a_changed_mcp_setup_is_named_in_what_is_left_to_do(world, script):
    commit(world.upstream, script, "pin 2\n", "new pin")
    world.release("0.3.0")
    r = world.run("--yes")
    assert r["mcp_setup"] is True
    assert f"in {world.clone}, run `bash mcp/setup.sh`" in r["next"]     # which folder's script
    assert "powershell -ExecutionPolicy Bypass -File mcp\\setup.ps1" in r["next"]
    assert "the MCP server's setup changed" in r["next"]
    assert git(world.clone, "tag") == ""                # the release's tag is not brought along


@pytest.mark.parametrize("latest", ["0.2.0", "0.1.9"], ids=["same", "older-than-this-copy"])
def test_nothing_newer_changes_nothing_and_fetches_nothing(world, monkeypatch, latest):
    world.latest = latest
    called = []
    monkeypatch.setattr(selfupdate, "_fast_forward", lambda *a: called.append(a))
    before = world.head()
    assert world.run("--yes") == {"updated": False, "version": "0.2.0", "latest": latest}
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
    assert e.value.code == EXIT_FAILED and "could not fetch release v0.3.0" in e.value.message
    assert world.head() == before


def test_a_second_update_moves_on_and_a_missing_release_after_it_is_still_a_failure(world):
    world.release("0.3.0")
    assert world.run("--yes")["updated"] is True
    world.release("0.4.0", text="three\n")
    world.latest = "0.4.0"
    assert world.run("--yes")["updated"] is True and words(world.clone / "f.txt") == ["three"]
    # the ref of the last release is still there: a failed fetch must not pass for an update
    world.latest = "0.5.0"
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert "could not fetch release v0.5.0" in e.value.message and world.head() == before


def test_a_clone_already_at_the_release_reports_that_nothing_moved(world, monkeypatch):
    # the tree is at the release but still says 0.2.0 (a release whose version was not bumped)
    world.release("0.3.0")
    git(world.clone, "pull", "-q", "--ff-only", str(world.upstream), "refs/tags/v0.3.0")
    before = world.head()
    merged = _no_harness_import_after_the_merge(monkeypatch)
    r = world.run("--yes")
    assert merged
    assert r["updated"] is False and (r["from"], r["to"]) == ("0.2.0", "0.3.0")
    assert "v0.3.0 is already in this clone's history" in r["note"]
    assert "next" not in r                                   # nothing to restart
    assert r["clone"] == str(world.clone)
    assert world.head() == before


# ---- what git itself refuses or allows ----------------------------------------------------------

@pytest.mark.parametrize("how", ["unstaged", "staged", "autostash-on", "autostash-on-the-branch"])
def test_a_local_edit_the_release_would_overwrite_stops_the_update(world, how):
    world.release("0.3.0")
    (world.clone / "f.txt").write_text("my own change\n", encoding="utf-8")
    if how == "staged":
        git(world.clone, "add", "f.txt")
    # with either setting git would stash the edit and leave conflict markers, exit code 0
    if how == "autostash-on":
        git(world.clone, "config", "merge.autoStash", "true")
    if how == "autostash-on-the-branch":
        git(world.clone, "config", "branch.main.mergeOptions", "--autostash")
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and "git status" in e.value.hint
    assert "f.txt" in e.value.message                        # git's own words name the file
    assert world.head() == before and words(world.clone / "f.txt") == ["my", "own", "change"]


@pytest.mark.parametrize("ignored", [False, True], ids=["untracked", "ignored"])
def test_a_file_of_the_users_that_the_release_starts_tracking_is_kept(world, tmp_path, ignored):
    # an ignored file is the case git overwrites silently unless told not to
    commit(world.upstream, "notes.txt", "the release's\n", "a new file")
    world.release("0.3.0")
    if ignored:
        (tmp_path / "excludes").write_text("notes.txt\n", encoding="utf-8")
        git(world.clone, "config", "core.excludesFile", (tmp_path / "excludes").as_posix())
    (world.clone / "notes.txt").write_text("my own notes\n", encoding="utf-8")
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and "notes.txt" in e.value.message
    assert world.head() == before and words(world.clone / "notes.txt") == ["my", "own", "notes"]


def test_a_local_edit_the_release_does_not_touch_is_carried_along(world):
    world.release("0.3.0")
    (world.clone / "mcp" / "setup.sh").write_text("my pin\n", encoding="utf-8")
    r = world.run("--yes")
    assert r["updated"] is True and r["mcp_setup"] is False     # the release did not change it
    assert words(world.clone / "f.txt") == ["two"]
    assert words(world.clone / "mcp" / "setup.sh") == ["my", "pin"]


def test_a_branch_with_commits_of_its_own_stops_the_update(world):
    world.release("0.3.0")
    commit(world.clone, "mine.txt", "x\n", "my own commit")
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and world.head() == before
    assert "could not fast-forward" in e.value.message       # the merge refused, not the fetch


def test_a_branch_set_to_squash_its_merges_is_still_fast_forwarded(world):
    # with this setting git would write the release into the files and leave the branch behind
    world.release("0.3.0")
    git(world.clone, "config", "branch.main.mergeOptions", "--squash")
    r = world.run("--yes")
    assert r["updated"] is True and git(world.clone, "status", "--short") == ""
    assert world.head() == git(world.upstream, "rev-parse", "v0.3.0^{commit}")


@pytest.mark.parametrize("options", ["--strategy=ours", "--squash"])
def test_a_merge_that_git_calls_done_but_is_not_the_release_is_a_failure(world, monkeypatch,
                                                                         options):
    # this clone's own settings make `git merge` do something else and exit 0: with "ours" a
    # merge commit that keeps the old files; with squash (were its flag ever lost) the release
    # written into the files while the branch stays. Neither may be reported as an update.
    world.release("0.3.0")
    git(world.clone, "config", "branch.main.mergeOptions", options)
    git(world.clone, "config", "user.name", "t")             # "ours" makes a commit and needs one
    git(world.clone, "config", "user.email", "t@example.invalid")
    if options == "--squash":
        monkeypatch.setattr(selfupdate, "_MERGE",
                            tuple(flag for flag in selfupdate._MERGE if flag != "--no-squash"))
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_FAILED and "is not at release v0.3.0" in e.value.message
    assert "mergeOptions" in e.value.hint and "git status" in e.value.hint
    assert "repairs neither" in e.value.hint
    assert world.head() != git(world.upstream, "rev-parse", "v0.3.0^{commit}")


@pytest.mark.parametrize(("before", "after", "release"), [(None, "aaa", "rrr"),
                                                         ("bbb", None, "rrr"),
                                                         ("bbb", "aaa", None)],
                         ids=["before-unknown", "after-unknown", "release-unknown"])
def test_a_commit_git_could_not_name_never_fails_a_finished_update(monkeypatch, before, after,
                                                                  release):
    # the check speaks only when all three commits are known; with all three, these would fail
    monkeypatch.setattr(selfupdate, "_release_commit", lambda git_path: release)
    monkeypatch.setattr(selfupdate, "_git", lambda *a, **k: pytest.fail("git was asked"))
    assert selfupdate._refuse_unless_landed("git", before, after, "0.3.0") is None
    monkeypatch.setattr(selfupdate, "_release_commit", lambda git_path: "rrr")
    with pytest.raises(HarnessError):
        selfupdate._refuse_unless_landed("git", "bbb", "aaa", "0.3.0")


def test_a_clone_already_past_the_release_reports_that_nothing_moved(world):
    # on the branch tip, beyond the release, with a VERSION that still says 0.2.0
    world.release("0.3.0")
    commit(world.upstream, "f.txt", "past the release\n", "work after the release")
    git(world.clone, "pull", "-q", "--ff-only", str(world.upstream), "main")
    before = world.head()
    r = world.run("--yes")
    assert r["updated"] is False and "v0.3.0 is already in this clone's history" in r["note"]
    assert world.head() == before and words(world.clone / "f.txt") == ["past", "the", "release"]


def test_a_shallow_clone_is_updated(world, tmp_path, monkeypatch):
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", world.upstream.as_uri(), str(shallow))
    world.release("0.3.0")
    monkeypatch.setattr(selfupdate, "REPO", shallow)
    assert world.run("--yes")["updated"] is True and words(shallow / "f.txt") == ["two"]


def _start(operation: str, folder: Path) -> None:
    """Leave `folder` in the middle of a bisect, of a rebase stopped by a failing step, of a
    rebase with git's other backend stopped on a change that does not apply, or of a revert."""
    if operation == "bisect":
        git(folder, "bisect", "start")
        git(folder, "bisect", "bad")
        git(folder, "bisect", "good", "HEAD~1")
    elif operation == "rebase":
        git(folder, "rebase", "--exec", "false", "HEAD~1", expect=1)
    else:
        git(folder, "checkout", "-q", "--detach")           # a worktree is detached already
        commit(folder, "f.txt", "mine 1\n", "mine 1")
        commit(folder, "f.txt", "mine 2\n", "mine 2")
        if operation == "rebase-apply":
            git(folder, "rebase", "--apply", "--onto", "HEAD~2", "HEAD~1", expect=1)
        else:       # a revert that stops on a conflict, which is then settled and staged
            git(folder, "revert", "--no-edit", "HEAD~1", expect=1)
            (folder / "f.txt").write_text("settled\n", encoding="utf-8")
            git(folder, "add", "f.txt")


@pytest.mark.parametrize("operation", ["rebase", "rebase-apply", "bisect", "revert"])
@pytest.mark.parametrize("where", ["clone", "worktree"])
def test_an_operation_in_progress_stops_it_before_anything_is_asked(world, tmp_path, monkeypatch,
                                                                   operation, where):
    # refused by this verb, before anything is asked or fetched
    world.release("0.3.0")
    folder = world.clone
    if where == "worktree":             # a worktree keeps this state in a folder of its own
        folder = tmp_path / "work tree"         # and its path, with a space, is one answer line
        git(world.clone, "worktree", "add", "-q", "--detach", str(folder))
        monkeypatch.setattr(selfupdate, "REPO", folder)
        # here git answers with an absolute path (a drive letter on Windows), not a relative one
        assert os.path.isabs(git(folder, "rev-parse", "--git-path", "BISECT_LOG"))
    _start(operation, folder)
    before = git(folder, "rev-parse", "HEAD")
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    named = "a rebase or `git am`" if operation == "rebase-apply" else f"a {operation}"
    assert e.value.code == EXIT_REFUSED
    assert f"in progress in this clone: {named};" in e.value.message
    # the hint is what an agent tries next: it must not be told to abort the user's rebase
    assert "git status" in e.value.hint and "tells its user" in e.value.hint
    assert world.asked == []
    assert git(folder, "rev-parse", "HEAD") == before
    assert "refs/fso-harness" not in git(world.clone, "for-each-ref")      # nothing was fetched


def test_a_bisect_in_the_main_clone_does_not_stop_a_worktree_of_it(world, tmp_path, monkeypatch):
    # each working tree is judged by its own state, not by the repository's shared folder
    world.release("0.3.0")
    tree = tmp_path / "tree"
    git(world.clone, "worktree", "add", "-q", "--detach", str(tree))
    _start("bisect", world.clone)
    monkeypatch.setattr(selfupdate, "REPO", tree)
    assert world.run("--yes")["updated"] is True and words(tree / "f.txt") == ["two"]


def test_a_bisect_that_starts_during_the_fetch_stops_the_merge(world):
    world.release("0.3.0")

    def start_one():
        _start("bisect", world.clone)
        return []
    world.sessions = [[], start_one]        # runs where sessions are asked about again
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_REFUSED and "in this clone: a bisect;" in e.value.message
    assert world.head() == before and world.asked == [1]


@pytest.mark.parametrize("answer", ["refused-the-question", "too-few-lines", "an-empty-line"])
def test_a_git_that_cannot_say_where_its_state_is_refuses_nothing_here(world, monkeypatch, answer):
    world.release("0.3.0")
    real = selfupdate._git
    here, nowhere = str(world.clone), str(world.clone / "no-such-entry")
    rows = len(selfupdate._IN_PROGRESS)
    # each answer would refuse a clean clone if the one guard it is aimed at were missing: a
    # failed question that still printed paths that exist; one line too few; an empty line
    # (which, joined onto the clone's folder, is the folder itself)
    code, printed = {"refused-the-question": (129, "\n".join([here] * rows)),
                     "too-few-lines": (0, "\n".join([here] * (rows - 1))),
                     "an-empty-line": (0, "\n".join(["", *[nowhere] * (rows - 1)]))}[answer]

    def no_git_path(git_path, *a, **k):
        if "--git-path" in a:
            return subprocess.CompletedProcess(a, code, printed, "")
        return real(git_path, *a, **k)
    monkeypatch.setattr(selfupdate, "_git", no_git_path)
    assert world.run("--yes")["updated"] is True


def test_a_state_folder_with_a_space_in_its_path_is_still_found(world, tmp_path, monkeypatch):
    # git prints one path a line; a path is not to be cut at its spaces
    spaced = tmp_path / "a folder" / "BISECT_LOG"
    spaced.parent.mkdir()
    spaced.write_text("", encoding="utf-8")
    nowhere = str(tmp_path / "no-such-entry")
    real = selfupdate._git

    def answers(git_path, *a, **k):
        if "--git-path" in a:
            return subprocess.CompletedProcess(a, 0, "\n".join([nowhere, nowhere, str(spaced),
                                                                nowhere]) + "\n", "")
        return real(git_path, *a, **k)
    monkeypatch.setattr(selfupdate, "_git", answers)
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_REFUSED and "a bisect;" in e.value.message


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
    r = world.run("--yes")
    assert r["updated"] is True and words(tree / "f.txt") == ["two"]
    assert r["clone"] == str(tree) and words(world.clone / "f.txt") == ["one"]   # which folder


def test_git_variables_from_the_callers_environment_do_not_redirect_the_update(world, tmp_path,
                                                                             monkeypatch):
    world.release("0.3.0")
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / "index-of-a-hook"))   # what a git hook sets
    # configuration handed over in the environment is the user's and must still reach git
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(other / "no-hooks"))
    seen = {}
    real = subprocess.run
    monkeypatch.setattr(selfupdate.subprocess, "run",
                        lambda argv, **kw: seen.update(kw["env"]) or real(argv, **kw))
    assert world.run("--yes")["updated"] is True
    assert words(world.clone / "f.txt") == ["two"] and not (other / "f.txt").exists()
    assert not (other / "index-of-a-hook").exists()
    assert seen["GIT_CONFIG_COUNT"] == "1" and not set(selfupdate._GIT_REDIRECTS) & set(seen)


# ---- refusals before anything is asked or fetched ----------------------------------------------

def _refused(world, code=EXIT_REFUSED, flags=("--yes",)) -> HarnessError:
    """Run the verb expecting a refusal that leaves the clone where it was; return the error."""
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run(*flags)
    assert e.value.code == code and world.head() == before
    return e.value


class _Stream:
    """A stand-in for sys.stdin or sys.stdout that is, or is not, a terminal."""
    def __init__(self, terminal: bool, fd: int = 1):
        self.terminal, self.fd = terminal, fd

    def isatty(self) -> bool:
        return self.terminal

    def fileno(self) -> int:
        return self.fd

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        pass


def _streams(monkeypatch, stdin: object, stdout: object) -> None:
    """Put stand-ins in place of the two streams; True/False make a _Stream."""
    monkeypatch.setattr(selfupdate.procs, "is_terminal", lambda fd: True)
    for fd, name, value in ((70, "stdin", stdin), (71, "stdout", stdout)):
        monkeypatch.setattr(selfupdate.sys, name,
                            _Stream(value, fd) if isinstance(value, bool) else value)


@pytest.mark.parametrize(("stdin", "stdout"), [(False, False), (False, True), (True, False)],
                         ids=["neither", "only-stdout", "only-stdin"])
def test_without_a_terminal_on_both_sides_it_refuses_unless_yes_is_given(world, monkeypatch,
                                                                       stdin, stdout):
    # "only-stdin" is an agent's shell on a system where its null stdin counts as a terminal
    world.release("0.3.0")
    _streams(monkeypatch, stdin, stdout)
    err = _refused(world, flags=())
    assert world.asked == []                                 # GitHub was not even asked
    # the hint is what an agent tries next: it must send it to its user, not to the flag
    assert "--yes" not in err.hint and "tells its user" in err.hint
    assert "both be a terminal" in err.hint                  # and a person learns what was seen


def test_at_a_terminal_it_runs_without_the_flag(world, monkeypatch):
    world.release("0.3.0")
    _streams(monkeypatch, True, True)
    assert world.run()["updated"] is True


@pytest.mark.parametrize("null", [(70, 71), (70,), (71,)], ids=["both", "stdin", "stdout"])
def test_a_null_device_that_says_it_is_a_terminal_is_none(world, monkeypatch, null):
    # Issue #26: NUL does on Windows, so a scheduled job with both streams on it updated unasked.
    _streams(monkeypatch, True, True)
    monkeypatch.setattr(selfupdate.procs, "is_terminal", lambda fd: fd not in null)
    _refused(world, flags=())


@pytest.mark.linux
def test_a_real_terminal_is_one_whatever_its_size():
    # A new pseudo-terminal is 0 by 0, as over some ssh and serial lines.
    master, slave = os.openpty()
    child = "import sys; from fsoctl import selfupdate; sys.exit(int(selfupdate._at_terminal()))"
    try:
        for stdin, want in ((slave, 1), (subprocess.DEVNULL, 0)):
            done = subprocess.run([sys.executable, "-c", child], cwd=REPO, stdin=stdin,
                                  stdout=slave, timeout=60, check=False)
            assert done.returncode == want
    finally:
        os.close(master)
        os.close(slave)


def test_both_streams_on_the_real_null_device_are_no_terminal():
    child = "import sys; from fsoctl import selfupdate; sys.exit(int(selfupdate._at_terminal()))"
    done = subprocess.run([sys.executable, "-c", child], cwd=REPO, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, timeout=60, check=False)
    assert done.returncode == 0


def test_the_time_limit_holds_while_a_helper_of_git_keeps_its_output_open(world, monkeypatch,
                                                                          tmp_path):
    # Issue #26: on Windows the wait went on until the helper ended. The stand-in for git starts
    # a helper, as Git for Windows' wrapper does, and neither ends in time. (On Linux the limit
    # held before too.)
    real, up = subprocess.run, tmp_path / "helper-is-up"
    helper = [sys.executable, "-c",
              f"import pathlib, time; pathlib.Path({str(up)!r}).touch(); time.sleep(40)"]
    wrapper = f"import subprocess; subprocess.run({helper!r})"
    monkeypatch.setattr(selfupdate.subprocess, "run",
                        lambda argv, **kw: real([sys.executable, "-c", wrapper], **kw))
    start = time.monotonic()
    with pytest.raises(HarnessError) as e:
        selfupdate._git("git", "fetch", timeout=8)
    assert up.exists()                           # else this run showed nothing
    assert e.value.code == EXIT_TIMEOUT and time.monotonic() - start < 30
    assert e.value.hint.startswith("git may still be running: wait until it has ended")


@pytest.mark.parametrize("kind", ["missing", "closed", "not-a-stream"])
def test_a_stdin_that_is_missing_or_closed_is_not_a_terminal(world, monkeypatch, kind):
    closed = open(os.devnull, encoding="utf-8")              # noqa: SIM115 - closed on purpose
    closed.close()                                           # its isatty() raises ValueError
    stdin = {"missing": None, "closed": closed, "not-a-stream": object()}[kind]   # None: pythonw
    _streams(monkeypatch, stdin, True)
    _refused(world, flags=())


def test_a_real_process_started_as_an_agents_shell_starts_it_is_refused(tmp_path):
    # The command in a process of its own, with no stdin and its output read through a pipe: the
    # real streams of each CI system, which no stand-in shows. On macOS the refusal is the one
    # by name. The child is pointed away from this checkout and from GitHub first, so that a
    # broken gate fails this test and does nothing else.
    child = ("import sys; from pathlib import Path; from fsoctl import cli, selfupdate; "
             "selfupdate.REPO = Path(sys.argv[1]); selfupdate.REPO_URL = sys.argv[1]; "
             "selfupdate.update.newest_release = lambda: None; "
             "sys.exit(cli.main(['--json', 'update']))")
    done = subprocess.run([sys.executable, "-c", child, str(tmp_path / "no-clone")], cwd=REPO,
                          env=dict(os.environ, FSO_HARNESS_NO_UPDATE_CHECK="1"),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
                          check=False)
    assert done.returncode == EXIT_REFUSED, (done.stdout, done.stderr)
    mac = sys.platform == "darwin"
    expected = "not available on macos" if mac else "for a person at a terminal"
    assert expected in done.stdout + done.stderr, (done.stdout, done.stderr)


def test_running_sessions_stop_it_before_anything_is_asked(world):
    world.release("0.3.0")
    world.sessions = [["fso-harness-s1a2b3c4d.scope", "fso-harness-s9z8y7x6w.scope"]]
    err = _refused(world)
    assert "stop sessions s1a2b3c4d, s9z8y7x6w (" in err.hint and world.asked == []


def test_a_session_that_starts_during_the_fetch_stops_the_merge(world):
    world.release("0.3.0")
    world.sessions = [[], ["fso-harness-s1a2b3c4d.scope"]]   # none at first, one after the fetch
    _refused(world)
    assert world.asked == [1] and words(world.clone / "f.txt") == ["one"]
    assert "refs/fso-harness/release" in git(world.clone, "for-each-ref")     # after the fetch


@pytest.mark.parametrize("error", [FileNotFoundError("systemctl"),
                                   subprocess.TimeoutExpired("systemctl", 10),
                                   HarnessError(EXIT_TIMEOUT, "systemctl failed", "")],
                         ids=["missing", "slow", "failed"])
def test_sessions_that_cannot_be_asked_about_stop_it_too(world, error):
    def fails():
        raise error
    world.sessions = [fails]
    err = _refused(world, EXIT_FAILED)                       # an unknown is not "none"
    assert "could not tell" in err.message and "left as they are" in err.hint
    assert world.asked == []
    assert "systemctl" in err.message                        # the cause is carried along


def test_a_copy_that_is_not_a_clone_is_refused(world, tmp_path, monkeypatch):
    plain = tmp_path / "installed-copy"
    plain.mkdir()
    monkeypatch.setattr(selfupdate, "REPO", plain)
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    # git's own reason is in the message; nothing about "inside another repository"
    assert e.value.code == EXIT_REFUSED and world.asked == []
    # git's own reason follows these words (not asserted: git may be translated). Not "inside
    # some other repository", which this folder is not.
    assert "git cannot use" in e.value.message


def test_a_copy_that_sits_inside_some_other_repository_is_refused(world, monkeypatch):
    # git looks upward past a `.git` entry that is not a repository (a broken or emptied one):
    # looking for the entry alone would let the OTHER repository be fetched into and merged
    inside = world.clone / "vendor" / "fso-harness"
    (inside / ".git").mkdir(parents=True)
    monkeypatch.setattr(selfupdate, "REPO", inside)
    world.release("0.3.0")
    before = world.head()
    with pytest.raises(HarnessError) as e:
        world.run("--yes")
    assert e.value.code == EXIT_REFUSED and world.asked == [] and world.head() == before
    assert "is not the top folder of a git clone" in e.value.message
    assert "refs/fso-harness" not in git(world.clone, "for-each-ref")


def test_another_fetch_between_the_fetch_and_the_merge_does_not_change_what_is_merged(world):
    # an editor's background fetch rewrites FETCH_HEAD; the release must still be what lands
    world.release("0.3.0")
    commit(world.upstream, "f.txt", "past the release\n", "work after the release")

    def background_fetch():
        git(world.clone, "fetch", "-q", str(world.upstream), "main")
        return []
    world.sessions = [[], background_fetch]        # runs where sessions are asked about again
    assert world.run("--yes")["updated"] is True
    assert words(world.clone / "f.txt") == ["two"]


def test_macos_is_refused_by_name(world, monkeypatch):
    monkeypatch.setattr(selfupdate.platform, "NAME", "macos")
    world.sessions = [["never asked"]]                       # there is no way to ask on macOS
    err = _refused(world)
    assert err.message == "fsoctl update is not available on macos" and world.asked == []
    assert world.sessions == [["never asked"]] and "manual steps" in err.hint


def test_git_missing_is_a_usage_error(world, monkeypatch):
    monkeypatch.setattr(selfupdate.programs, "find", lambda name: None)
    assert "git was not found" in _refused(world, EXIT_USAGE).message


# ---- how git is run -----------------------------------------------------------------------------

def test_git_gets_no_stdin_no_prompts_and_a_timeout(world, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, **kw)
        kw["stdout"].write("abc\n")
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(selfupdate.subprocess, "run", fake_run)
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    assert selfupdate._head("/usr/bin/git") == "abc"
    assert seen["argv"] == ["/usr/bin/git", "-C", str(world.clone), "-c",
                            "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30",
                            "-c", "credential.interactive=false", "rev-parse", "HEAD"]
    assert seen["stdin"] is subprocess.DEVNULL and seen["timeout"] == selfupdate._LOCAL_TIMEOUT_SEC
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0" and "GIT_DIR" not in seen["env"]


def test_a_git_that_does_not_finish_is_a_timeout(world, monkeypatch):
    def hangs(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(selfupdate.subprocess, "run", hangs)
    with pytest.raises(HarnessError) as e:
        selfupdate._git("git", "fetch")
    assert e.value.code == EXIT_TIMEOUT and "git status" in e.value.hint


def test_an_output_file_that_fails_does_not_say_that_git_did_nothing(world, monkeypatch):
    # QA AT-6, WP-1: after a finished merge, "that step changed nothing" was false, and a bare
    # OSError made the finished update a failed one.
    def full(*args, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(selfupdate.tempfile, "TemporaryFile", full)
    with pytest.raises(HarnessError) as e:
        selfupdate._git("git", "merge")
    assert e.value.code == EXIT_FAILED and "the output of git merge could not be kept" in \
        e.value.message
    assert "git status" in e.value.hint and "changed nothing" not in e.value.hint


def test_a_git_that_cannot_be_started_is_a_failure_in_our_own_words(world, monkeypatch):
    def gone(argv, **kw):
        raise FileNotFoundError(argv[0])
    monkeypatch.setattr(selfupdate.subprocess, "run", gone)
    with pytest.raises(HarnessError) as e:
        selfupdate._git("git", "fetch")
    assert e.value.code == EXIT_FAILED and "git fetch could not be started" in e.value.message


def test_the_fetch_takes_one_tag_from_the_harness_address_and_nothing_else(world, monkeypatch):
    world.release("0.3.0")
    calls = []
    real = selfupdate._git
    monkeypatch.setattr(selfupdate, "_git",
                        lambda git_path, *a, **k: calls.append((a, k)) or real(git_path, *a, **k))
    world.run("--yes")
    fetch, how = next(c for c in calls if c[0][0] == "fetch")
    assert fetch == ("fetch", "--no-tags", str(world.upstream),
                     "+refs/tags/v0.3.0:refs/fso-harness/release")
    assert how == {"timeout": selfupdate._FETCH_TIMEOUT_SEC}     # the network step waits longer
    assert selfupdate._FETCH_TIMEOUT_SEC > selfupdate._LOCAL_TIMEOUT_SEC
    merge, how = next(c for c in calls if c[0][0] == "merge")
    assert merge == (*selfupdate._MERGE, "refs/fso-harness/release") and how == {}
    assert merge[:2] == ("merge", "--ff-only")


@pytest.mark.parametrize("breaks", ["rev-parse", "diff"])
@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("git", 60), FileNotFoundError("git")],
                         ids=["timeout", "git-gone"])
def test_a_git_that_fails_after_the_merge_does_not_fail_the_update(world, monkeypatch, breaks,
                                                                  error):
    world.release("0.3.0")
    merged = _no_harness_import_after_the_merge(monkeypatch)
    real = subprocess.run

    def run_that_breaks_after_the_merge(argv, **kw):
        if merged and breaks in argv:
            raise error
        return real(argv, **kw)
    monkeypatch.setattr(selfupdate.subprocess, "run", run_that_breaks_after_the_merge)
    r = world.run("--yes")
    assert r["updated"] is True and r["mcp_setup"] is None
    assert "may have changed" in r["next"]
    assert words(world.clone / "f.txt") == ["two"]


def test_gits_own_message_is_what_an_error_carries():
    done = subprocess.CompletedProcess
    both = done([], 1, "to stdout\n", "fatal: the\n  reason\n")
    assert selfupdate._said(both) == "fatal: the reason"            # stderr first, on one line
    assert selfupdate._said(done([], 1, "only stdout\n", "")) == "only stdout"
    assert selfupdate._said(done([], 128, "", "")) == "exit code 128"
    assert len(selfupdate._said(done([], 1, "", "x" * 5000))) == selfupdate._CLIP


def test_a_git_that_prints_bytes_outside_utf8_does_not_break_the_command(world, monkeypatch):
    # a localized git on Windows writes its messages in the system's code page
    real = subprocess.run

    def odd_git(argv, **kw):
        child = ("import sys; sys.stdout.buffer.write(b'\\xc3\\xa9\\xff'); "
                 "sys.stderr.buffer.write(b'fatal: \\xff\\xfe'); sys.exit(1)")
        return real([sys.executable, "-c", child], **kw)
    monkeypatch.setattr(selfupdate.subprocess, "run", odd_git)
    done = selfupdate._git("git", "fetch")
    assert done.returncode == 1 and selfupdate._said(done).startswith("fatal:")
    assert done.stdout == "\u00e9\ufffd"


def test_the_setup_answer_is_unknown_when_either_commit_is(world):
    assert selfupdate._setup_changed("git", None, "abc") is None
    assert selfupdate._setup_changed("git", "abc", None) is None


# ---- through the command line -------------------------------------------------------------------

def test_the_command_line_takes_yes_as_a_plain_flag(world, monkeypatch, capsys):
    world.release("0.3.0")
    monkeypatch.setattr(selfupdate.sys, "stdin", _Stream(False))
    assert cli.main(["--json", "update"]) == EXIT_REFUSED            # no terminal, no flag
    assert world.asked == []
    capsys.readouterr()
    assert cli.main(["--json", "update", "--yes"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["updated"] is True and out["to"] == "0.3.0"
    assert words(world.clone / "f.txt") == ["two"]


def test_a_person_reads_what_is_left_to_do_one_step_per_line(world, capsys):
    world.release("0.3.0")
    assert cli.main(["update", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "next: \n  - restart Claude Code sessions" in out and "\n  - the bridge" in out


# ---- where it is, and is not, offered -----------------------------------------------------------

def test_update_is_a_command_line_verb_and_not_an_mcp_tool():
    cli._load_verb_modules()
    assert "update" in cli.VERBS
    server = (REPO / "mcp" / "server.py").read_text(encoding="utf-8")
    assert '"update"' not in server
    assert not re.search(r"""def \w*update\w*\(|_ctl\(\s*["']\w*update""", server)


def test_the_real_address_and_folder_are_the_harness_own():
    # every other test replaces both, so this is the only check on where code really comes from
    assert _REAL_URL == "https://github.com/dustinspace217/fso-harness.git"
    assert "/repos/dustinspace217/fso-harness/" in selfupdate.update.RELEASES_URL
    assert (_REAL_REPO / "fsoctl" / "selfupdate.py").is_file()
