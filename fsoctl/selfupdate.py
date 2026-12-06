"""`fsoctl update`: move a clone of the harness to the latest release, when a person asks.

The update notice (update.py) only says that a newer release exists. This verb is the one way
the harness changes its own code, and it is built so that a person decides it (owner,
2026-12-06: "Notification, not silent update", then, for this command: "Build it"):

- It is a command-line verb only. The MCP server has no tool for it (tests pin that), so an agent
  cannot update the harness through its tools.
- When it is not run at a terminal (a pipe-backed agent shell, a script, cron) it refuses unless
  --yes is given, and the refusal tells an agent to stop and tell its user. This is a speed bump
  for the reflex "the notice named a command, run it", not a lock: anything that can run
  commands can pass --yes or sit behind a terminal. What actually tells an agent not to update
  is the notice text and the guide.

What it does, and what it leaves to git:
- It asks GitHub which release is the latest (update.newest_release, the notice's own request).
- It fetches that ONE tag from the harness's own address (HTTPS, no credentials needed,
  whatever remotes the clone has) into a ref of its own, and fast-forwards the clone to that ref
  (`git merge --ff-only --no-overwrite-ignore`). That never loses work: git itself refuses when
  a local edit or an untracked file would be overwritten or the branch has gone its own way, and
  it carries along edits to files the release does not touch. So this verb adds no checks of
  its own for those (probed 2026-12-06: a lightweight and an annotated tag, a missing tag, an
  overlapping edit, and an ignored file, which git overwrites silently without that flag).
- This process runs nothing from the new code: not the MCP setup script, not an import. It tells
  the person what is left to do. Two things outside this process do run: git itself applies the
  clone owner's own configuration and hooks, as for any git command (a URL rewrite, a post-merge
  hook); and an MCP server that is already running starts the new package on its next tool call,
  which is why the reply says to restart sessions.

Nothing is fetched or merged while a harness session runs: the code under a running session must
not change, and the bridge in the game folder is replaced at the next launch. Sessions are asked
about twice, before anything and again right before the merge. A LIMIT: a launch that is still
starting has no session yet and is not seen, and neither is an idle MCP server.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import platform, update
from .cli import VERSION, register
from .errors import EXIT_FAILED, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_USAGE, HarnessError
from .platform import programs, scope

REPO = Path(__file__).resolve().parent.parent      # the clone this copy runs from
# Where releases are fetched from: the same repository update.RELEASES_URL asks about. A fixed
# public address is the same for every clone and needs no credentials of its own (the user's git
# configuration still applies to it: a URL rewrite to ssh would use their key).
REPO_URL = "https://github.com/dustinspace217/fso-harness.git"
_FETCH_TIMEOUT_SEC = 120.0      # one tag and the commits it needs, over the network
_LOCAL_TIMEOUT_SEC = 60.0       # git steps that only touch the clone
_CLIP = 600                     # characters of git's own message carried into an error
# Given to every git call: git itself gives up on a transfer that stays under 1000 bytes a
# second for 30 seconds (git-config, http.lowSpeedLimit/Time). WHY as well as the timeout below:
# Python's timeout kills only the process it started, not the helper git starts for HTTPS, so a
# dead connection is better ended by git.
_GIT_OPTIONS = ("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30")
# Removed from git's environment so that a caller's GIT_DIR (set by a hook or a wrapper script
# the command was started from) cannot misdirect it to some other repository than the clone
# named with -C: git's own list of such variables (`git rev-parse --local-env-vars`, git 2.56)
# plus GIT_NAMESPACE. Not a security boundary: whoever sets the environment also sets PATH.
_GIT_REDIRECTS = ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS",
                  "GIT_CONFIG_COUNT", "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE",
                  "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE", "GIT_INDEX_FILE",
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
                   help="run without a terminal (a script, or an agent the user asked to update)")


def _git(git: str, *args: str, timeout: float = _LOCAL_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run git on the clone and return the finished process (the caller reads returncode).

    Receives git's full path (programs.find) and the arguments after `-C <clone>`. A fixed
    argument list, no shell, no stdin and no terminal prompts, so git does not wait at a
    password prompt nobody can answer (a program the user's own git configuration names, such
    as ssh, can still ask in its own way). Raises EXIT_TIMEOUT when git does not finish in
    `timeout` seconds and EXIT_FAILED when it cannot be started.
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECTS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run([git, "-C", str(REPO), *_GIT_OPTIONS, *args], env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise HarnessError(EXIT_TIMEOUT, f"git {args[0]} did not finish in {timeout:.0f}s",
                           f"run `git status` in {REPO} to see its state, then try again") from e
    except OSError as e:
        raise HarnessError(EXIT_FAILED, f"git {args[0]} could not be started: {e}",
                           "that step changed nothing") from e


def _said(done: subprocess.CompletedProcess) -> str:
    """git's own message for an error text: stderr, else stdout, on one line and clipped."""
    text = " ".join((done.stderr or done.stdout or "").split())
    return text[:_CLIP] or f"exit code {done.returncode}"


def _at_terminal() -> bool:
    """True when stdin AND stdout are both terminals.

    WHY both: what an agent's shell hands a command as stdin differs by system (a pipe, the null
    device), and whether a null device counts as a terminal is the C runtime's call, not ours.
    A shell that captures the command's output reads it through a pipe, which is a terminal
    nowhere. The price: `fsoctl update | tee log` at a real terminal needs --yes.
    """
    try:
        return all(s is not None and s.isatty() for s in (sys.stdin, sys.stdout))
    except (ValueError, OSError):       # a stream that was closed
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
                           f"{getattr(e, 'message', e)}",
                           "the clone was not changed. Fix that, then run `fsoctl update` "
                           "again") from e
    busy = [u.removeprefix("fso-harness-").removesuffix(".scope") for u in units]
    if busy:
        raise HarnessError(EXIT_REFUSED, "harness sessions are running; nothing was changed",
                           f"stop sessions {', '.join(busy)} (`fsoctl stop <id>`), then run "
                           "`fsoctl update` again")


def _preflight(yes: bool) -> str:
    """Refuse everything that can be refused before anything is asked or fetched; return git's
    full path. Order: what this system cannot do, who is asking, whether git exists, whether
    there is a clone, whether sessions run."""
    if platform.NAME == "macos":
        # macOS falls through to the Linux modules (platform/__init__.py), which ask about
        # sessions through systemd; macOS has none, so the session check could only fail.
        raise HarnessError(EXIT_REFUSED, "fsoctl update is not available on macos",
                           'the manual steps in README "Updating" work there')
    if not yes and not _at_terminal():
        # The hint is what an agent reads next (errors.py), and the agents that get here are the
        # ones that ran the command without being asked: it must not hand them the way through.
        # --yes is in --help and the README, for the person who wants it.
        raise HarnessError(EXIT_REFUSED, "fsoctl update is for a person at a terminal",
                           "run it yourself in a terminal. An agent stops here and tells its "
                           "user that `fsoctl update` is theirs to run")
    git = programs.find("git")
    if git is None:
        raise HarnessError(EXIT_USAGE, "git was not found on PATH",
                           'install git, or follow the manual steps in README "Updating"')
    if not _is_clone_top(git):
        raise HarnessError(EXIT_REFUSED, f"{REPO} is not the top folder of a git clone, so there "
                           "is nothing to fast-forward",
                           "this needs a git clone of the harness (not a ZIP download or an "
                           'installed copy): README "Updating"')
    _refuse_while_sessions_run()
    return git


def _is_clone_top(git: str) -> bool:
    """True when the folder above the package is itself the top of a git working tree (a clone
    or a git worktree of one).

    WHY ask git and not look for a `.git` entry: git looks upward from the folder it is given, so
    a copy of the harness that merely sits INSIDE some other repository would have that other
    repository fetched into and merged. Only "the top folder is exactly this one" rules that out.
    """
    top = _git(git, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        return False
    try:
        return os.path.samefile(top.stdout.strip(), REPO)
    except OSError:
        return False


def _head(git: str) -> str | None:
    """Return the clone's current commit id, or None when git cannot say."""
    done = _git(git, "rev-parse", "HEAD")
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def _fast_forward(git: str, newest: str) -> None:
    """Fetch release `newest` and fast-forward the clone to it. Raises EXIT_FAILED with git's own
    message when either step is refused; a refused fetch changes nothing, and a refused merge
    leaves the fetched commits unused (harmless, and the next run fetches them again)."""
    # --no-tags and one refspec: nothing else of the repository's is taken, no local tag is
    # made, and an unrelated local tag cannot get in the way. The "+" lets the ref move from the
    # previous release to this one. `newest` is X.Y.Z from update.py's own check, so the ref is
    # digits and dots.
    fetched = _git(git, "fetch", "--no-tags", REPO_URL,
                   f"+refs/tags/v{newest}:{_RELEASE_REF}", timeout=_FETCH_TIMEOUT_SEC)
    if fetched.returncode != 0:
        raise HarnessError(EXIT_FAILED, f"git could not fetch release v{newest}: {_said(fetched)}",
                           'nothing was changed. Check the network, or see README "Updating"')
    _refuse_while_sessions_run()      # asked again: the fetch took a while
    # --no-overwrite-ignore: without it git replaces, without a word, a file the user has told
    # git to ignore when the release starts tracking that path (probed 2026-12-06).
    merged = _git(git, "merge", "--ff-only", "--no-overwrite-ignore", _RELEASE_REF)
    if merged.returncode != 0:
        raise HarnessError(EXIT_FAILED, "git could not fast-forward this clone to release "
                           f"v{newest}: {_said(merged)}",
                           f"run `git status` in {REPO}. A fast-forward stops when a local edit "
                           "or an untracked file would be overwritten or the branch has commits "
                           "of its own; if git named files it could not write, the clone may be "
                           "part-way")


def _setup_changed(git: str, before: str | None, after: str | None) -> bool | None:
    """True when the MCP server's setup scripts differ between the two commits, False when they do
    not, None when it could not be worked out. Never raises: it runs after the merge, where
    nothing may turn a finished update into a failed command."""
    if not before or not after:
        return None
    try:
        done = _git(git, "diff", "--name-only", before, after, "--", *_SETUP_FILES)
    except (HarnessError, OSError):
        return None
    return bool(done.stdout.strip()) if done.returncode == 0 else None


def _report(git: str, before: str | None, newest: str) -> dict:
    """Build the reply after a merge that git accepted. Nothing here raises, and nothing imports:
    the files on disk are the new release now, and this process must not run any of them.

    `next` is one text with a step per line, because this reply is read by a person (the
    command line prints each value as it is) and addressed to them (`next_is_for`).
    """
    try:
        after = _head(git)
    except (HarnessError, OSError):
        after = None
    if after is not None and after == before:
        # git said "Already up to date": the clone holds the release though its VERSION is older
        return {"updated": False, "from": VERSION, "to": newest, "clone": str(REPO),
                "note": f"this clone already holds release v{newest}; nothing was moved"}
    setup = _setup_changed(git, before, after)
    steps = ["restart Claude Code sessions: an MCP server that is still running starts the new "
             "code on its next tool call"]
    if setup is not False:
        # True, or unknown: say it either way, the script is safe to run again
        steps.append("run `bash mcp/setup.sh` (Windows: `mcp\\setup.ps1`): the MCP server's setup "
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
                           "nothing was changed. Check the network (or no release is published "
                           'yet); README "Updating" has the manual steps')
    mine, theirs = update.parse(VERSION), update.parse(newest)
    if mine is None or theirs is None or theirs <= mine:
        return {"updated": False, "version": VERSION, "latest": newest}
    before = _head(git)
    _fast_forward(git, newest)
    return _report(git, before, newest)
