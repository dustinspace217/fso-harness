"""`fsoctl update`: move a clone of the harness to the latest release, when a person asks.

The update notice (update.py) only says that a newer release exists. This verb is the one way
the harness changes its own code, and it is built so that a person decides it (owner,
2026-12-06: "Notification, not silent update", then, for this command: "Build it"):

- It is a command-line verb only. The MCP server has no tool for it (tests pin that), so an agent
  cannot update the harness through its tools.
- When it is not run at a terminal (a pipe-backed agent shell, cron, output sent to a file) it
  refuses unless --yes is given, and the refusal tells an agent to stop and tell its user. This
  is a speed bump for the reflex "the notice named a command, run it", not a lock: anything that
  can run commands can pass --yes or sit behind a terminal. What actually tells an agent not to
  update is the notice text and the guide.

What it does, and what it leaves to git:
- It asks GitHub which release is the latest (update.newest_release, the notice's own request).
- It fetches that ONE tag from the harness's own address (HTTPS, no credentials needed,
  whatever remotes the clone has) into a ref of its own, and fast-forwards the clone to that ref
  (`git merge --ff-only`, with the flags at _MERGE). That overwrites no file of the user's: git
  itself refuses when a local edit or an untracked file would be overwritten or the branch has
  gone its own way, and it carries along edits to files the release does not touch. So this
  verb adds no checks of its own for those (probed 2026-12-06: a lightweight and an annotated
  tag, a missing tag, an overlapping edit); the flags at _MERGE close the three cases where the
  user's git settings make git overwrite or half-apply without refusing.
- This process runs nothing from the new code: not the MCP setup script, not an import. It tells
  the person what is left to do. Two things outside this process do run: git itself applies the
  clone owner's own configuration and hooks, as for any git command (a URL rewrite, a post-merge
  hook); and an MCP server that is already running starts the new package on its next tool call,
  which is why the reply says to restart sessions.

Nothing is fetched or merged while a harness session runs: the code under a running session must
not change, and the bridge in the game folder is replaced at the next launch. Sessions are asked
about twice, before anything and again right before the merge. LIMITS (README "Updating"): a
launch that is still starting has no session yet and is not seen, neither is an idle MCP server,
and on Windows only sessions of the same login and runtime folder are.

A rebase, a bisect or a revert of the clone in progress is refused by this verb, because git
does not refuse it: it fast-forwards under them (probed 2026-12-06).
"""
import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import platform, update
from .cli import VERSION, register
from .errors import EXIT_FAILED, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from .platform import procs, programs, scope

REPO = Path(__file__).resolve().parent.parent      # the clone this copy runs from
# Where releases are fetched from: the same repository update.RELEASES_URL asks about. A fixed
# public address is the same for every clone and needs no credentials of its own (the user's git
# configuration still applies to it: a URL rewrite to ssh would use their key).
REPO_URL = "https://github.com/dustinspace217/fso-harness.git"
_FETCH_TIMEOUT_SEC = 120.0      # one tag and the commits it needs, over the network
_LOCAL_TIMEOUT_SEC = 60.0       # git steps that only touch the clone
_CLIP = 600                     # characters of git's own message carried into an error
# Given to every git call: git itself gives up on a transfer that stays under 1000 bytes a
# second for 30 seconds (git-config, http.lowSpeedLimit/Time). WHY as well as the timeouts
# above: Python's timeout kills only the process it started, not the helper git starts for
# HTTPS, so a dead connection is better ended by git.
# credential.interactive=false (git-config: "To avoid the possibility of user interactivity from
# Git ... Some credential helpers respect this option as well"; an older git ignores the key):
# git does not ask for credentials, and helpers that honour the setting open no login window,
# for a fetch that needs none. GIT_TERMINAL_PROMPT in _git only covers the terminal.
_GIT_OPTIONS = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30",
                "-c", "credential.interactive=false")
# How the release is merged. Each flag after --ff-only switches off something git would
# otherwise do without a word and with exit code 0 (each probed 2026-12-06):
# --no-overwrite-ignore: replace a file the user has told git to ignore, when the release starts
#   tracking that path.
# --no-autostash: with merge.autoStash, or --autostash in branch.<name>.mergeOptions, stash an
#   edit the release overwrites, fast-forward, put the edit back and leave conflict markers in
#   the harness's own file. (The flag needs git 2.27; an older git has no auto-stash for a merge
#   and refuses the flag by name, which stops the update with the files and the branch as they
#   were.)
# --no-squash: with --squash in branch.<name>.mergeOptions, write the release into the files
#   and the index and leave the branch where it was.
_MERGE = ("merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", "--no-squash")
# Removed from git's environment so that a caller's GIT_DIR (set by a hook or a wrapper script
# the command was started from) cannot misdirect it to some other repository than the clone
# named with -C: git's own list of such variables (`git rev-parse --local-env-vars`, git 2.56)
# plus GIT_NAMESPACE, MINUS the three that carry configuration (GIT_CONFIG, GIT_CONFIG_COUNT,
# GIT_CONFIG_PARAMETERS). WHY those stay: they are how a container or a wrapper hands git a
# proxy, a CA bundle or safe.directory, and without them git could not reach GitHub or would
# refuse the clone. Not a security boundary: whoever sets the environment also sets PATH.
_GIT_REDIRECTS = ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_OBJECT_DIRECTORY", "GIT_DIR",
                  "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE", "GIT_INDEX_FILE",
                  "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX",
                  "GIT_SHALLOW_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE")
_SETUP_FILES = ("mcp/setup.sh", "mcp/setup.ps1")    # the MCP server's pinned package lives here
# The fetched release goes into this ref and the merge names it. WHY not FETCH_HEAD: any other
# fetch in the clone (an editor's background fetch) rewrites FETCH_HEAD, and one landing between
# the fetch and the merge made the merge take that other commit (QA SA-3, reproduced). Nothing
# else writes this ref; it stays behind after an update, pointing at the last release fetched.
_RELEASE_REF = "refs/fso-harness/release"


def _configure(p: argparse.ArgumentParser) -> None:
    p.add_argument("--yes", action="store_true",
                   help="run without a terminal (cron, a pipe, an agent the user asked to update)")


def _git(git: str, *args: str, timeout: float = _LOCAL_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run git on the clone and return the finished process (the caller reads returncode).

    Receives git's full path (programs.find) and the arguments after `-C <clone>`. A fixed
    argument list, no shell, no stdin and no terminal prompts, so git does not wait at a
    password prompt nobody can answer (a program the user's own git configuration names, such
    as ssh, can still ask in its own way). Raises EXIT_TIMEOUT when git does not finish in
    `timeout` seconds and EXIT_FAILED when it cannot be started.

    WHY files and not pipes: after a timeout on Windows, subprocess.run waits for every process
    that holds the pipes, and Git for Windows' git.exe is a wrapper around the real git. Measured
    in the VM (2026-12-14): a 1 s limit returned after 15 s with pipes, when the helper ended,
    and after 1 s with files. Nothing ends the helpers, and on Windows the real git is one, so
    after a timeout it may still be at work: the hint says to wait for it.
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECTS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        with (tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out,
              tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err):
            try:
                done = subprocess.run([git, "-C", str(REPO), *_GIT_OPTIONS, *args], env=env,
                                      stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                      timeout=timeout, check=False)
            except subprocess.TimeoutExpired as e:
                raise HarnessError(EXIT_TIMEOUT, f"git {args[0]} did not finish in {timeout:.0f}s",
                                   "git may still be running: wait until it has ended (a `git "
                                   "fsmonitor--daemon` stays), then run `git status` in "
                                   f"{REPO}. If it was the merge: no changes listed and the "
                                   "release as the last commit means the update is done (README "
                                   '"Updating" says what is left to do); changed files you did '
                                   "not edit mean it stopped part-way, which running `fsoctl "
                                   "update` again does not repair: restore them with git "
                                   "first") from e
            except OSError as e:
                raise HarnessError(EXIT_FAILED, f"git {args[0]} could not be started: {e}",
                                   "that step changed nothing") from e
            for f in (out, err):
                f.seek(0)
            done.stdout, done.stderr = out.read(), err.read()
            return done
    except OSError as e:          # the files, not git: it may have done its work
        raise HarnessError(EXIT_FAILED, f"the output of git {args[0]} could not be kept: {e}",
                           f"is the temporary folder full? `git status` in {REPO} says what "
                           "state the clone is in") from e


def _said(done: subprocess.CompletedProcess) -> str:
    """git's own message for an error text: stderr, else stdout, on one line and clipped."""
    text = " ".join((done.stderr or done.stdout or "").split())
    return text[:_CLIP] or f"exit code {done.returncode}"


def _at_terminal() -> bool:
    """True when stdin AND stdout are both terminals.

    WHY both: what an agent's shell hands a command as stdin differs by system (a pipe, the null
    device). A shell that captures the command's output reads it through a pipe, which is a
    terminal nowhere. The price: `fsoctl update | tee log` at a real terminal needs --yes.
    isatty() alone is not enough: on Windows the null device says yes (procs.is_terminal).
    """
    try:
        return all(s is not None and s.isatty() and procs.is_terminal(s.fileno())
                   for s in (sys.stdin, sys.stdout))
    except (AttributeError, ValueError, OSError):   # a stand-in with no isatty; a closed stream
        return False


def _refuse_while_sessions_run() -> None:
    """Refuse (EXIT_REFUSED) while any harness session runs, as the bridge refresh does
    (bridge_install.install): the code under a running session must not change. When the
    question itself cannot be answered (systemctl missing or slow) that is EXIT_FAILED: an
    unknown is not "none"."""
    try:
        units = scope.active_units()
    except (HarnessError, OSError, subprocess.TimeoutExpired) as e:
        raise HarnessError(EXIT_FAILED, "could not tell whether harness sessions are running: "
                           f"{e.message if isinstance(e, HarnessError) else e}",
                           "your files and branch were left as they are. Fix that and run "
                           "`fsoctl update` again, or follow the manual steps in README "
                           '"Updating"') from e
    busy = [u.removeprefix("fso-harness-").removesuffix(".scope") for u in units]
    if busy:
        raise HarnessError(EXIT_REFUSED, "harness sessions are running; your files and branch "
                           "were left as they are",
                           f"stop sessions {', '.join(busy)} (`fsoctl stop <id>`), then run "
                           "`fsoctl update` again")


def _preflight(yes: bool) -> str:
    """Refuse everything that can be refused before anything is asked or fetched; return git's
    full path. Order: what this system cannot do, who is asking, whether git exists, whether
    there is a clone, whether a rebase, bisect or revert is in progress, whether sessions
    run."""
    if platform.NAME == "macos":
        # macOS falls through to the Linux modules (platform/__init__.py), which ask about
        # sessions through systemd; macOS has none, so the session check could only fail.
        raise HarnessError(EXIT_REFUSED, "fsoctl update is not available on macos",
                           'the manual steps in README "Updating" work there')
    if not yes and not _at_terminal():
        # The hint is what an agent reads next (errors.py), and the agents that get here are the
        # ones that ran the command without being asked: it must not name the flag as the next
        # thing to try. --yes is in --help and the README, for the person who wants it.
        raise HarnessError(EXIT_REFUSED, "fsoctl update is for a person at a terminal",
                           "its input and its output must both be a terminal (a pipe or a "
                           "captured output is not one); `fsoctl update --help` has more. An "
                           "agent stops here and tells its user that `fsoctl update` is theirs "
                           "to run")
    git = programs.find("git")
    if git is None:
        raise HarnessError(EXIT_USAGE, "git was not found on PATH",
                           "install git, then run `fsoctl update` again")
    _refuse_unless_clone_top(git)
    _refuse_mid_operation(git)
    _refuse_while_sessions_run()
    return git


def _refuse_unless_clone_top(git: str) -> None:
    """Refuse (EXIT_REFUSED) unless the folder above the package is itself the top of a git
    working tree (a clone, or a git worktree of one).

    WHY ask git and not look for a `.git` entry: git looks upward from the folder it is given, so
    a copy of the harness that merely sits INSIDE some other repository would have that other
    repository fetched into and merged. WHY ask for the prefix: in a work tree it is empty
    exactly at the top folder, and no path has to come back from git to be compared here. A
    bare repository has an empty prefix too, hence the first question (probed 2026-12-06: a
    clone, a subfolder, a worktree, a bare repository, a plain folder). When git cannot read the
    folder at all, its own words go into the message: they name the cause (no repository, an
    ownership it does not trust, a broken worktree link).
    """
    asked = _git(git, "rev-parse", "--is-inside-work-tree", "--show-prefix")
    if asked.returncode != 0:
        raise HarnessError(EXIT_REFUSED, f"git cannot use {REPO} as a clone: {_said(asked)}",
                           "this needs a git clone of the harness (not a ZIP download or an "
                           "installed copy). If it is one, the message says what git objects "
                           'to. README "Updating"')
    if asked.stdout.split() != ["true"]:
        # no pointer to the README's manual steps here: `git pull` in this folder would act on
        # the repository it sits in
        raise HarnessError(EXIT_REFUSED, f"{REPO} is not the top folder of a git clone",
                           "it sits inside some other repository, or in one with no files "
                           "checked out. This needs a git clone of the harness of its own (not "
                           "a ZIP download or an installed copy)")


# What git keeps in its own folder while one of these is in progress, and what to call each.
# Only operations git fast-forwards under with exit code 0 are listed (each probed 2026-12-06);
# a merge or a cherry-pick in progress git refuses by itself.
_IN_PROGRESS = (("rebase-merge", "a rebase"), ("rebase-apply", "a rebase or `git am`"),
                ("BISECT_LOG", "a bisect"), ("REVERT_HEAD", "a revert"))


def _refuse_mid_operation(git: str) -> None:
    """Refuse (EXIT_REFUSED) while a rebase, a bisect or a revert of this clone is in progress.

    WHY this verb looks, when it leaves local edits and a detached HEAD to git: git refuses
    those when work would be lost, but it fast-forwards in the middle of these with exit code 0
    (probed 2026-12-06). Under a rebase or a bisect the commit moves out from under the
    operation, and its later `bisect reset` or `rebase --abort` goes back to the old commit: an
    update reported as done is undone without a word. Under a revert whose conflicts are
    settled, git's merge removes the commit message the revert was holding, and finishing the
    revert then fails (owner, 2026-12-06, on refusing: "Do it if it's what is best").

    WHY ask git where the files are: a linked worktree keeps its own elsewhere (probed: a bisect
    in one worktree does not show in another). A non-zero exit or
    an answer of another shape skips the check, as before it existed: the same git has just
    read this folder for the clone test, and a miss costs what it did then. A git that hangs or
    cannot be started stops the command like any other step.
    """
    asked = _git(git, "rev-parse", *(arg for name, _ in _IN_PROGRESS
                                     for arg in ("--git-path", name)))
    places = asked.stdout.rstrip("\n").split("\n")     # not splitlines: a path may hold U+2028
    if asked.returncode != 0 or len(places) != len(_IN_PROGRESS):
        return
    # a path git prints is relative to the clone's top folder or absolute (a drive letter
    # included); join handles both. A path Python cannot use as printed (bytes outside UTF-8, a
    # git that prints /c/... to a native Windows Python) does not exist, which skips the check
    busy = sorted({what for (_, what), place in zip(_IN_PROGRESS, places, strict=True)
                   if place and os.path.exists(os.path.join(REPO, place))})
    if busy:
        raise HarnessError(EXIT_REFUSED, f"in progress in this clone: {' and '.join(busy)}; "
                           "your files and branch were left as they are",
                           # addressed to the person: an agent must not abort a rebase it did
                           # not start to get an update through
                           f"that is the user's to finish or abort (`git status` in {REPO} "
                           "says how); an agent stops here and tells its user. A fast-forward "
                           "now can break it or be undone by it")


def _head(git: str) -> str | None:
    """Return the clone's current commit id, or None when git cannot say."""
    done = _git(git, "rev-parse", "HEAD")
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def _fast_forward(git: str, newest: str) -> None:
    """Fetch release `newest` and fast-forward the clone to it. Raises EXIT_REFUSED when a
    session, a rebase, a bisect or a revert has started since the first look, and EXIT_FAILED
    with git's own
    message when either step is refused; a refused fetch leaves the clone and the release ref as
    they were, and a refused merge leaves the fetched release under the ref, unused."""
    # --no-tags and one refspec: nothing else of the repository's is taken, no local tag is
    # made (a refspec with a destination would otherwise bring the tag along), and an unrelated
    # local tag cannot get in the way. The "+" lets the ref be replaced even by a release that
    # does not descend from the last one fetched. `newest` is X.Y.Z from update.py's own check,
    # so the ref is digits and dots.
    fetched = _git(git, "fetch", "--no-tags", REPO_URL,
                   f"+refs/tags/v{newest}:{_RELEASE_REF}", timeout=_FETCH_TIMEOUT_SEC)
    if fetched.returncode != 0:
        raise HarnessError(EXIT_FAILED, f"git could not fetch release v{newest}: {_said(fetched)}",
                           'nothing was changed. Check the network, or see README "Updating"')
    _refuse_while_sessions_run()      # asked again: the fetch took a while
    _refuse_mid_operation(git)        # likewise; the two looks are independent
    merged = _git(git, *_MERGE, _RELEASE_REF)
    if merged.returncode != 0:
        raise HarnessError(EXIT_FAILED, "git could not fast-forward this clone to release "
                           f"v{newest}: {_said(merged)}",
                           f"run `git status` in {REPO}. A fast-forward stops when a local edit "
                           "or an untracked file would be overwritten or the branch has commits "
                           "of its own; if git named files it could not write, the clone may be "
                           "part-way")


def _setup_changed(git: str, before: str | None, after: str | None) -> bool | None:
    """True when the MCP server's setup scripts differ between the two commits, False when they do
    not, None when it could not be worked out. Never raises: it runs after the merge, where a
    git that cannot answer must not turn a finished update into a failed command."""
    if not before or not after:
        return None
    try:
        done = _git(git, "diff", "--name-only", before, after, "--", *_SETUP_FILES)
    except HarnessError:        # every failure of _git: a timeout, a git that cannot be started
        return None
    return bool(done.stdout.strip()) if done.returncode == 0 else None


def _release_commit(git: str) -> str | None:
    """Return the commit the release ref points at (an annotated tag peeled to its commit), or
    None when git cannot say. Never raises."""
    try:
        done = _git(git, "rev-parse", "--verify", "--quiet", f"{_RELEASE_REF}^{{commit}}")
    except HarnessError:
        return None
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def _refuse_unless_landed(git: str, before: str | None, after: str | None, newest: str) -> None:
    """Raise EXIT_FAILED when git's own answers show that the merge it reported as done did not
    put this clone at the release.

    WHY: `git merge` obeys the user's configuration, and three settings in a row were found
    that make it do something else with exit code 0 (the flags at _MERGE close two; the third,
    probed 2026-12-06: `--strategy=ours` in branch.<name>.mergeOptions makes a merge commit that
    keeps the old files). This check does not depend on having found them all: after a merge
    the clone's commit is the release's, or it did not move and already contains the release.
    Returns without a word when a commit id is unknown: an unknown must not fail a finished
    update.
    """
    release = _release_commit(git)
    if before is None or after is None or release is None or after == release:
        return
    if after == before:
        try:
            contains = _git(git, "merge-base", "--is-ancestor", release, after).returncode
        except HarnessError:
            return
        if contains != 1:       # 0: already at or past the release; else git cannot say
            return
    raise HarnessError(EXIT_FAILED, "git reported the merge as done, but this clone is not at "
                       f"release v{newest}",
                       f"run `git status` and `git log -1` in {REPO}: either a merge commit was "
                       "made that keeps the old files, or the release sits staged while the "
                       "branch did not move. Running `fsoctl update` again repairs neither. "
                       "This clone's git configuration or hooks may be why "
                       "(branch.<name>.mergeOptions, a default merge strategy). Put your own "
                       "edits somewhere safe before undoing it by hand")


def _report(git: str, before: str | None, newest: str) -> dict:
    """Build the reply after a merge that git accepted. Nothing here imports: the files on disk
    may be the new release now, and this process must not run any of them. It raises in one case
    only: git's own answers show the clone is not at the release (_refuse_unless_landed); a git
    that cannot answer never turns a finished update into a failed command.

    `next` is one text with a step per line, because this reply is read by a person (the
    command line prints each value as it is) and addressed to them (`next_is_for`).
    """
    try:
        after = _head(git)
    except HarnessError:
        after = None
    _refuse_unless_landed(git, before, after, newest)
    if after is not None and after == before:
        # git said "Already up to date". What was checked is the history, not the files, and
        # the note says no more than that (a merge commit made by a strategy that keeps the
        # old files also has the release in its history).
        return {"updated": False, "from": VERSION, "to": newest, "clone": str(REPO),
                "note": f"release v{newest} is already in this clone's history; nothing was "
                        f"moved. If `fsoctl version` still says {VERSION}, look at `git log -1` "
                        "in the clone"}
    setup = _setup_changed(git, before, after)
    steps = ["restart Claude Code sessions: an MCP server that is still running starts the new "
             "code on its next tool call"]
    if setup is not False:
        # True, or unknown: say it either way, the script is safe to run again
        steps.append(f"in {REPO}, run `bash mcp/setup.sh` (Windows: `powershell "
                     "-ExecutionPolicy Bypass -File mcp\\setup.ps1`): the MCP server's setup "
                     + ("changed" if setup else "may have changed"))
    steps.append("the bridge in the game folder is replaced at the next launch")
    return {"updated": True, "from": VERSION, "to": newest, "clone": str(REPO),
            "mcp_setup": setup, "next": "".join(f"\n  - {step}" for step in steps),
            "next_is_for": "the person running the harness; an agent reports these steps"}


@register("update", "move this clone to the latest release (for a person; needs --yes otherwise)",
          _configure)
def _update(args: argparse.Namespace) -> dict:
    """Fast-forward this clone to the latest release. Returns {"updated": false, "version",
    "latest"} when there is nothing newer, {"updated": false, "from", "to", "clone", "note"} when
    the clone already holds the release, else {"updated": true, "from", "to", "clone",
    "mcp_setup", "next", "next_is_for"}. The off switch of the daily check does not apply: here
    a person has asked."""
    git = _preflight(args.yes)
    newest = update.newest_release()
    if newest is None:
        raise HarnessError(EXIT_FAILED, "could not learn the latest release from GitHub",
                           "nothing was changed. Check the network (GitHub is given "
                           f"{update.ASKED_WAIT_SEC:.0f} seconds to answer, and limits how often "
                           "one address may ask), or no release is published yet; README "
                           '"Updating" has the manual steps')
    mine, theirs = update.parse(VERSION), update.parse(newest)
    if mine is None or theirs is None or theirs <= mine:
        return {"updated": False, "version": VERSION, "latest": newest}
    before = _head(git)
    _fast_forward(git, newest)
    return _report(git, before, newest)
