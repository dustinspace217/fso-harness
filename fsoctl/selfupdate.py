"""`fsoctl update`: move a clone of the harness to the latest release, when a person asks.

The update notice (update.py) only says that a newer release exists. This verb is the one way
the harness changes its own code, and it is built so that a person decides it (owner,
2026-12-06: "Notification, not silent update", then, for this command: "Build it"):

- It is a command-line verb only. The MCP server has no tool for it (tests pin that), so an agent
  cannot update the harness through its tools.
- Without a terminal on stdin (an agent's shell, a script) it refuses unless --yes is given. An
  agent that reads the notice and runs the command by reflex is stopped; a person who asks an
  agent to update gets a command that says so (--yes).

What it does, and what it leaves to git:
- It asks GitHub which release is the latest (update.newest_release, the notice's own request).
- It fetches that ONE tag from the harness's own address, anonymously over HTTPS, whatever
  remotes the clone has, and fast-forwards the clone to it (`git merge --ff-only`). A fast-forward
  never loses work: git itself refuses when a local edit would be overwritten or the branch has
  gone its own way, and it carries along edits to files the release does not touch. So this verb
  adds no checks of its own for those (probed 2026-12-06 for a lightweight and an annotated tag,
  a missing tag and an overlapping edit).
- It runs nothing from the new code: not the MCP setup script, not an import. It tells the person
  what is left to do.

Nothing is fetched or merged while a harness session runs: the code under a running session must
not change, and the bridge in the game folder is replaced at the next launch.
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
# public HTTPS address needs no credentials and no key, and is the same for every clone.
REPO_URL = "https://github.com/dustinspace217/fso-harness.git"
_FETCH_TIMEOUT_SEC = 120.0      # one tag and the commits it needs, over the network
_LOCAL_TIMEOUT_SEC = 60.0       # git steps that only touch the clone
_CLIP = 600                     # characters of git's own message carried into an error
# Variables that would point git at some other repository than the clone named with -C.
_GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                  "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE")
_SETUP_FILES = ("mcp/setup.sh", "mcp/setup.ps1")    # the MCP server's pinned package lives here


def _configure(p: argparse.ArgumentParser) -> None:
    p.add_argument("--yes", action="store_true",
                   help="run without a terminal (a script, or an agent the user asked to update)")


def _git(git: str, *args: str, timeout: float = _LOCAL_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run git on the clone and return the finished process (the caller reads returncode).

    Receives git's full path (programs.find) and the arguments after `-C <clone>`. A fixed
    argument list, no shell, no stdin and no prompts: a git that wants a password or a key
    passphrase must fail at once, not wait for input nobody can give. Raises EXIT_TIMEOUT when
    git does not finish in `timeout` seconds.
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECTS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run([git, "-C", str(REPO), *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired as e:
        raise HarnessError(EXIT_TIMEOUT, f"git {args[0]} did not finish in {timeout:.0f}s",
                           f"run `git status` in {REPO} to see its state, then try again") from e


def _said(done: subprocess.CompletedProcess) -> str:
    """git's own message for an error text: stderr, else stdout, on one line and clipped."""
    text = " ".join((done.stderr or done.stdout or "").split())
    return text[:_CLIP] or f"exit code {done.returncode}"


def _refuse_while_sessions_run() -> None:
    """Refuse (EXIT_REFUSED) while any harness session runs, as the bridge refresh does
    (bridge_install.install): the code under a running session must not change."""
    busy = [u.removeprefix("fso-harness-").removesuffix(".scope") for u in scope.active_units()]
    if busy:
        raise HarnessError(EXIT_REFUSED, "harness sessions are running; nothing was changed",
                           f"stop sessions {', '.join(busy)} (`fsoctl stop <id>`), then run "
                           "`fsoctl update` again")


def _preflight(yes: bool) -> str:
    """Refuse everything that can be refused before anything is asked or fetched; return git's
    full path. Order: what this system cannot do, who is asking, whether there is a clone, whether
    git exists, whether sessions run."""
    if platform.NAME == "macos":
        # Sessions are told apart by systemd scopes or Windows jobs; macOS has neither yet, so
        # "no session is running" cannot be established there.
        platform.unsupported("fsoctl update", 'README "Updating" (the manual steps work there)')
    stdin = sys.stdin
    if not yes and not (stdin is not None and stdin.isatty()):
        raise HarnessError(EXIT_REFUSED, "fsoctl update is for a person at a terminal",
                           "run it yourself in a terminal. From a script, or as an agent whose "
                           "user asked for the update, pass --yes")
    if not (REPO / ".git").exists():        # a folder in a clone, a file in a git worktree
        raise HarnessError(EXIT_REFUSED, f"{REPO} is not a git clone, so there is nothing to "
                           "fast-forward", "update the clone this copy was installed from, then "
                           'install it again (README "Updating")')
    git = programs.find("git")
    if git is None:
        raise HarnessError(EXIT_USAGE, "git was not found on PATH",
                           'install git, or follow the manual steps in README "Updating"')
    _refuse_while_sessions_run()
    return git


def _head(git: str) -> str | None:
    """Return the clone's current commit id, or None when git cannot say."""
    done = _git(git, "rev-parse", "HEAD")
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def _fast_forward(git: str, newest: str) -> None:
    """Fetch release `newest` and fast-forward the clone to it. Raises EXIT_FAILED with git's own
    message when either step is refused; a refused fetch changes nothing, and a refused merge
    leaves the fetched commits unused (harmless, and the next run fetches them again)."""
    # --no-tags and one ref: nothing else of the repository's is taken, no local tag is made
    # (the commit is used as FETCH_HEAD), and an unrelated local tag cannot get in the way.
    # `newest` is X.Y.Z from update.py's own check, so the ref is digits and dots.
    fetched = _git(git, "fetch", "--no-tags", REPO_URL, f"refs/tags/v{newest}",
                   timeout=_FETCH_TIMEOUT_SEC)
    if fetched.returncode != 0:
        raise HarnessError(EXIT_FAILED, f"git could not fetch release v{newest}: {_said(fetched)}",
                           'nothing was changed. Check the network, or see README "Updating"')
    _refuse_while_sessions_run()      # asked again: the fetch took a while
    merged = _git(git, "merge", "--ff-only", "FETCH_HEAD")
    if merged.returncode != 0:
        raise HarnessError(EXIT_FAILED, "git could not fast-forward this clone to release "
                           f"v{newest}: {_said(merged)}",
                           f"run `git status` in {REPO}. A fast-forward stops when a local edit "
                           "would be overwritten or the branch has commits of its own; if git "
                           "named files it could not write, the clone may be part-way")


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
    the files on disk are the new release now, and this process must not run any of them."""
    try:
        after = _head(git)
    except (HarnessError, OSError):
        after = None
    setup = _setup_changed(git, before, after)
    steps = []
    if setup is not False:
        # True, or unknown: say it either way, the script is safe to run again
        steps.append("run `bash mcp/setup.sh` (Windows: `mcp\\setup.ps1`): the MCP server's setup "
                     + ("changed" if setup else "may have changed"))
    steps += ["restart Claude Code sessions so they load the new server",
              "the bridge in the game folder is replaced at the next launch"]
    return {"updated": after is None or after != before, "from": VERSION, "to": newest,
            "mcp_setup": setup, "next": steps}


@register("update", "move this clone to the latest release (for a person; needs --yes otherwise)",
          _configure)
def _update(args: argparse.Namespace) -> dict:
    """Fast-forward this clone to the latest release. Returns {"updated": false, "version",
    "latest"} when there is nothing newer, else {"updated", "from", "to", "mcp_setup", "next"}.
    The off switch of the daily check does not apply: here a person has asked."""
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
