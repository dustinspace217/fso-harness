# Update notice and `fsoctl update` (2026-12-06)

## Status (updated 2026-12-06)
Phase: complete (2 of 2, plus the follow-up for issue #25)
Done: the notice (#24), `fsoctl update` (#27), the refusal during a rebase, bisect or revert (#28); release v0.2.0 cut on 29a61ee and the real command run against it
Next: nothing in this plan; issue #26 (two Windows points) waits for a Windows machine
Blocked: nothing

## Goal (quoted)
Dustin, 2026-12-06: "What would it take to add an auto-update function for other folks who download
and use the harness?" and, to the recommendation of a notice plus one command: "Go. I like your idea.
Notification, not silent update".

## Facts checked before planning (main aede4e1)
- People install by cloning and `pip install -e .` (or `uv tool install .`), then `mcp/setup.sh` and
  `mcp/register.sh` (README "Setup"). The MCP server runs from the clone.
- The version is the constant `fsoctl/cli.py VERSION = "0.1.0"`, repeated in pyproject.toml;
  tests/test_cli.py pins the string. No release tags, no GitHub releases.
- fsoctl makes no internet request today (no urllib/http use in fsoctl/). It never runs git.
- Prior art: package managers do updating (`uv tool upgrade`, `pipx upgrade`), but the harness is not
  published as a package and its MCP server lives in the clone. Publishing is a larger restructure
  (PyPI account, an entry point for the server) and is not this plan.

## Source of truth
The latest GitHub release tag of dustinspace217/fso-harness says whether something newer exists.
The local VERSION constant says what this copy is. Nothing else is trusted from the network: only
`tag_name` is read, and only when it matches `v?N.N.N`.

## Design
1. **Versions.** One release = bump VERSION and pyproject (a test keeps them equal), tag `vX.Y.Z`,
   `gh release create`. README gets a short "Releasing" note. First release when this merges.
2. **Notice** (new module fsoctl/update.py).
   - `check()` returns the latest version when it is newer than VERSION, else None. It reads a cache
     file in the state folder (`update-check.json`: when checked, what was found) and asks GitHub only
     when the cache is older than 24 hours: one GET to
     `https://api.github.com/repos/dustinspace217/fso-harness/releases/latest`, 2 s timeout, standard
     certificate checks, no credentials, no data about the user or the machine in the request.
   - Every failure (offline, rate limit, bad JSON, bad tag) is a quiet "nothing newer", and the
     attempt is cached too, so an offline machine pays the 2 s at most once a day.
   - Off switch: `FSO_HARNESS_NO_UPDATE_CHECK=1`. Also off inside the test suite by default.
   - Shown in two places only: `fsoctl version` (fields `latest`, `update`) and the `warnings` list of
     a launch reply. No other verb checks. Text: "fso-harness X.Y.Z is available (this is A.B.C): run
     `fsoctl update`".
3. **`fsoctl update`** (CLI verb; deliberately no MCP tool, so an agent can see a notice but only a
   person installs).
   - Works on a git clone: the folder above the package must be a git checkout whose remote points at
     the harness repository. Otherwise it refuses and prints what to run by hand.
   - Refuses while any harness session is running, when the working tree has local changes, or when
     the checkout is not on a branch.
   - Runs `git fetch --tags <that remote>` and `git merge --ff-only <latest release tag>`; reports
     old and new version. It runs nothing from the downloaded code.
   - When `mcp/setup.sh` or the MCP pin changed between the two versions, it says to run
     `bash mcp/setup.sh` (Windows: `mcp\setup.ps1`); it does not run it.
   - The bridge reinstalls itself at the next launch (existing behaviour).

## Smallest candidate (written before the design above)
Parts 1 and 2 only, with the notice carrying the two commands to run by hand
(`git -C <clone> pull --ff-only`, then `bash mcp/setup.sh` if it says so). It covers "tell people
they are behind". What part 3 adds: refusing while sessions run, refusing on a dirty tree, landing on
the release tag instead of whatever main holds, and one command instead of two.

## Files
- fsoctl/update.py (new, about 130 lines), fsoctl/cli.py (version fields, about 10), fsoctl/launcher.py
  (one warning, about 5), README.md (Updating, Releasing, what the check sends), docs/AGENT-GUIDE.md
  (one line), tests/test_update_unit.py (new), tests/test_cli.py (version pin), pyproject.toml.

## Risks named up front
- First outbound request by fsoctl: stated in the README with the off switch.
- A tag name reaches a git command line: validated against `v?N.N.N` first, passed as one argv item.
- Untestable here: Windows behaviour of the git steps (CI has git on all three runners; the tests use
  a temporary repository).

## Reviews
Architect scope audit before code. Then full QA, ELEVATED tier: code-reviewer, test-analyzer and
security-auditor (network code), mutation pass on fsoctl/update.py.

## Phase 2 as built: `fsoctl update` (fsoctl/selfupdate.py)
Source of truth: GitHub's latest release tag says what is newest (asked fresh, update.newest_release);
the code comes only from the harness's own repository address, one tag, fast-forward only; nothing
from the new code is run. Order: refuse what can be refused (macOS, no terminal without --yes, no
git, not the top folder of a clone, sessions running), ask GitHub, fetch `refs/tags/vB` from the fixed HTTPS address into
a ref of its own (`refs/fso-harness/release`) with --no-tags, ask about sessions again,
`git merge --ff-only --no-overwrite-ignore --no-autostash --no-squash` of that ref, check that
the clone is at the release, then report (whether the commit moved, whether mcp/setup.*
changed, what is left to do) with code that a git which cannot answer does not fail. Every git call: full path, fixed arguments, no stdin, no prompts, the caller's
GIT_DIR-style variables removed, a timeout (exit 5). Probe 2026-12-06: the fetch-one-tag and
fast-forward steps work for a lightweight and an annotated tag; a missing tag fails cleanly; an
overlapping local edit makes git refuse and leaves the file.

## Deviations
- **Phase 2, three changes to plan part 3, each put to Dustin as a Proposal and approved
  (2026-12-06: "Yes to all").** (1) The code is fetched from the harness's own GitHub address, not
  from whichever remote of the clone points there: no URL matching, no ssh keys or passwords, the
  same for every clone; someone on a fork is updated from the harness's repository if their branch
  can fast-forward. (2) No refusal for local edits or a detached HEAD: git's fast-forward already
  refuses to overwrite an edit and carries the others along. (3) Without a terminal the command
  refuses unless `--yes` is given; there is no y/N prompt.
- **Phase 2, from the design seat (other):** fetch only the one tag (`--tags` would take every tag
  and can fail on an unrelated local one); sessions are asked about again right before the merge;
  macOS is refused by name (sessions cannot be told apart there yet); a part-way merge is answered
  with "run `git status`"; the reply's `updated` comes from the commit before and after.
- **Phase 2, from the review (behavioral-change, all inside this command; nothing merged before
  them).** (1) The release is fetched into a ref of its own and that ref is merged: another fetch
  in the clone between the two steps made the merge take a different commit (reproduced by the
  security seat; two seats found it). (2) `--no-overwrite-ignore` on the merge: without it git
  replaced, without a word, a file the user had told git to ignore when a release started
  tracking that path (probed). (3) "At a terminal" means stdin AND stdout are terminals: what a
  null stdin looks like differs by system, and the code-review seat reads Windows as calling it a
  terminal; a real-process test runs on all three CI systems. Cost: `fsoctl update | tee` needs
  --yes. (4) The refusal's hint no longer names --yes: the hint is what an agent tries next, and
  the agents that see it are the ones that ran the command unasked. --yes stays in --help and
  the README. (5) The clone test asks git (work tree and prefix) instead of looking for a `.git`
  entry, so a copy sitting inside another repository is refused, and git's own reason is shown
  when it cannot read the folder. (6) A session check that
  cannot be answered, and a git that cannot be started, are this command's own errors saying
  nothing was changed. (7) git is given its own stall limit for the transfer. (8) A clone that
  already holds the release is answered "nothing was moved", with no steps to follow. (9) The
  reply's steps are one text, a step per line, restart first, addressed to the person. (10)
  `merge.autoStash` is switched off for the merge: with it on in the user's configuration git
  stashed an overlapping edit, fast-forwarded and left conflict markers with exit code 0
  (probed).
- **Phase 2, a fix of the first fix round (other).** That round widened the list of variables
  removed from git's environment to git's whole "local" list, which also dropped configuration a
  container or wrapper passes that way (a proxy, safe.directory). Two reviewers caught it; the
  three configuration variables stay now. Its first clone test compared a path printed by git
  and reported every git failure as "not a clone"; replaced as in (5).
- **Phase 2, known limits (accepted; in the module, the README or an error's hint, except the
  last, which is recorded here only).** A launch that is
  still starting, and an idle MCP server, are not seen by the session check. The terminal rule
  is a speed bump, not a lock. The user's own git configuration and hooks apply. A merge killed
  at its 60 s limit can leave the clone part-way (the hint says to run `git status`). The
  integrity of the code rests on git's HTTPS connection to GitHub; there is no signature check.
  On Windows, input and output both sent to the null device counted as a terminal until
  2026-12-14 (DEF-U-02 below).
- **Phase 2, from the cross-family pass (behavioral-change).** One of its reviewers found, and probes
  confirmed, that `branch.<name>.mergeOptions` on the harness clone's branch got past the
  first auto-stash fix (`--autostash`: conflict markers, exit code 0) and that `--squash`
  there wrote the release into the files and left the branch behind, answered "nothing was
  moved". The merge now carries `--no-autostash --no-squash`, and the `-c merge.autoStash`
  setting of the second fix round is gone (the flag covers both). Cost: git 2.27 or newer; an
  older git refuses the flag by name and the files and the branch stay as they were. Reading
  that fix, the same reviewer then predicted a third setting of the same kind and a probe confirmed it
  (`--strategy=ours` there: a merge commit that keeps the old files, exit code 0). So the
  command no longer trusts git's exit code alone: after the merge it checks that the clone's
  commit is the release's, or did not move and already contains it, and fails loudly
  otherwise (when git can say; a git that cannot answer does not fail a finished update). Its finding that tag pruning settings
  could delete local tags did not reproduce on git 2.56.1 (rejected, ledger row). The tests
  now run with an empty file in place of the developer's global git configuration. From the
  other two: the reply names the folder for the setup step and gives the Windows command
  that works under the default execution policy; `fsoctl update` gives GitHub 20 s (10 s a
  step) where the passing notice gives 4 s; git is told not to open a login window
  (`credential.interactive=false`); the test for "nothing is imported after the merge" watches
  the import itself.
- **Phase 2, the Proposal below was answered and built (follow-up PR; see DEF-U-01).** As first written:
- **Phase 2, open with Dustin (a Proposal, not built).** Two of its reviewers each found, and a probe
  confirmed, that git fast-forwards in the middle of a paused rebase or a bisect of the clone:
  the commit moves under them, and `bisect reset` or `rebase --abort` then undoes an update
  that was reported done. The README says not to do it. Refusing it would be a new refusal
  beside ruling 2 ("no refusal for local edits or a detached HEAD"), whose reason (git already
  refuses) does not cover this state: his call.
- **Phase 2, tracked for later (issues).** Windows: Python's timeout does not end git's helper
  processes, so a stalled fetch can outlast its limit (four seats); whether a null device
  counts as a terminal there (two seats). Both fixed 2026-12-14 (DEF-U-02 below).
- **Part 3 will be built, as a second PR (Dustin, 2026-12-06, to the Proposal to leave it out:
  "Build it").** The notice (parts 1 and 2) merges first; `fsoctl update` follows with a design
  seat before code and its own review; the first release, v0.2.0, is cut after both.
- **Part 3 was first held as a Proposal (scope-change, 2026-12-06; superseded by the line above).** The Architect scope audit
  returned FLAG-TO-USER: parts 1 and 2 cover "Notification, not silent update"; none of what part 3
  adds has a reported gap (git's own fast-forward already refuses to overwrite local edits, the
  bridge refresh already refuses while a session runs, every clone tracks main), and it trips three
  scope alarms (Windows git through the platform layer, code that first runs for real on other
  people's machines, a list of protective refusals). Dustin approved part 3 as part of the idea, so
  dropping it is his call: asked as a Proposal; until he answers the plan's part 3 stands unbuilt.
  Effect on function: the notice points at README "Updating" (two commands) instead of
  `fsoctl update`.
- **The launch notice shows once per check, not on every launch (other; from the audit).** A
  launch's warnings carry real alarms. `fsoctl version` shows it every time.
- **The check moved out of launch() into the `fsoctl launch` verb (behavioral-change; QA Phase A,
  three seats).** As first built it ran inside launcher.launch after the session was ready: a
  Ctrl-C or stop request during the network wait left the engine running with no reply, and the
  verbs that launch internally (validate, compare, renderer_compare, frame_stats, api_docs,
  fred_open, replay) asked GitHub and used up the day's notice in replies nobody reads. Now the
  verb asks before a session exists and records "shown" after the reply is built (file work only).
- **The attempt is recorded before GitHub is asked (behavioral-change; mutation pass and QA).**
  With a cache that could not be written, every command asked again. Now nothing is asked unless
  the attempt was written first, which also covers two launches at the same moment.
- **A hard 4 s limit on the whole check (behavioral-change; QA).** The 2 s socket timeout bounds
  each network step, not a name lookup or a reply sent in slow pieces (a seat measured 11 s). The
  request runs on a helper thread that is given up on after 4 s; the MCP launch budget counts it.
- **One guard for "never fails its caller" (other; QA).** A HarnessError from the state folder on
  Windows, a cache with an absurd number, JSON nested too deep: the public functions return
  nothing on any error short of a cancel, instead of each call site guarding.
- **A failed check keeps the release already known (behavioral-change; QA).**
- **The off switch travels with the MCP registration (scope-change; security seat).** Claude Code
  does not pass the shell's environment to the server, so mcp/register.sh and register.ps1 store
  FSO_HARNESS_NO_UPDATE_CHECK when it is set.
- **The notice says who acts (other; security seat):** "An agent reports this and does not update."
- **Left alone, with the reason (QA of the notice).** Two commands started in the same instant can
  both ask (no lock; one extra request). A withdrawn release stays announced until a newer one
  exists (GitHub's "no release" answer cannot be told from a failed check, and a failed check
  keeps what is known). A link that always needs more than 4 s never hears of a release through
  the notice. The Windows busy-file retry the session records use is not used for the cache (a
  lost write is one more request or one missing notice). `_load`/`_save` repeat features.py's
  cache helpers; the regular-file check and the bool guard in `_fresh` are more than the goal
  strictly needs and stay because they are tested and inert. register.ps1's stored list has no
  test (as before this change).

## Appendix: Deferments originated in Phase 2 (`fsoctl update`)
- **DEF-U-01 RESOLVED** in the follow-up PR for issue #25. The owner, asked whether to refuse or
  only warn: "Unsure of the implications. Do it if it's what is best." Built: `fsoctl update`
  refuses while a rebase, a bisect or a revert of the clone is in progress (the revert came from
  the follow-up's own cross-family pass, probed: git's merge removes the message a settled
  revert is holding), before anything is asked and again right before the merge. It asks git where that state lives
  (`rev-parse --git-path`), so a linked worktree is judged by its own; a plain detached HEAD is
  still moved to the release. As first recorded:
- **DEF-U-01** (found by two reviewers of the cross-family pass; decided in the third fix round; defer
  target: Dustin's ruling, before release v0.2.0; MEDIUM). Deferred: refusing `fsoctl update`
  while a rebase or bisect of the clone is in progress. Why: a new refusal beside ruling 2,
  whose reason does not cover this state. Signal: README "Updating" warns; issue #25 holds the
  probe and three options. Fix direction: ask git for the state files before the fetch and
  before the merge. Obsolete if: he rules for the README sentence only.
- **DEF-U-02** (found by the code-review seat and all three reviewers of the cross-family pass; decided at
  9321dba; defer target: the next work with a Windows machine in the loop; LOW). Deferred: a
  job object so the time limit ends git's helper processes on Windows, and the probe of
  whether a null device counts as a terminal there. Why: neither could be run during this
  review. Signal: issue #26 holds both probes. Fix direction: `win_scope.run`'s kill-on-close
  job; `GetConsoleMode` if the probe says so. Obsolete if: the probes show neither happens.
  RESOLVED 2026-12-14 (issue #26): both happen, measured in the Windows VM. With pipes a 1 s limit
  returned after 15.1 s, when the helper ended; with files as git's output, after 1.0 s, so files
  it is. No job object: the real git may outlive the limit, which the error's hint now says (it
  matters for the merge). `NUL` says it is a terminal, so `procs.is_terminal` asks for the
  console mode.
