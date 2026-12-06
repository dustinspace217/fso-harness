# Update notice and `fsoctl update` (2026-12-06)

## Status (updated 2026-12-06)
Phase: 1 of 2 (parts 1 and 2, the notice, through review; part 3, `fsoctl update`, is phase 2: Dustin "Build it")
Done: design, scope audit, the notice, Phase A of QA (code review, tests, security) and the fix round answering it (unit tier 2184 passed)
Next: the whole-PR read, PR and merge of the notice; then part 3 (design seat, build, review, PR); release v0.2.0 after both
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

## Deviations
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
