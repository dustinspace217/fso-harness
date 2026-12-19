# Repeatability, observation and lighter runs (2026-12-05)

## Status (updated 2026-12-06)
Phase: 2 of 4 done and merged (PR #1 as 98cd6cb, its cleanup as aede4e1)
Done: Phases 1-2 with their QA; the cleanup PR (issue #18 stays open for two items, DEF-Q-06); the MCP instructions now point at the watching tools
Next: Phase 3 (headless backend against a local FSO #7897 build); open issues #14, #17, #18, #19, #20, #22
Blocked: nothing

## Goal (quoted)
Dustin, 2026-12-05: "Goal is to increase your awareness of what happens ingame, boost efficient use of
resources, and increase repeatability through controlling seed values." And: "We're primarily focusing on
the harness side, but if there are items/suggestions that need engine work, we can build out a todo as an
Issue on the repo."

## Inputs
- Cloud Opus: HANDOFF.md + one commit (seeds, engine feature scan, reply stamps, held replay, trace and
  diverge, in-bridge event log, damage ledger, sitrep, summary, in-bridge wait, advance with interrupts,
  two issue drafts in docs/issues/).
- Gemini Argon: "fso-harness x FSO Integration Handoff" (PR matrix; Phase 1 damage observability,
  preflight probing, IPC latency; Phase 2 headless backend, frame barrier, hardlinked workspaces).
- Both rest on BTawaifi's split of FSO #7874. State checked 2026-12-05: merged #7894 (On Ship Damage),
  #7895 (afterburner on mission clock), #7896 (no unfocused pause under -noninteractive), #7957
  (subsystem __eq); open #7893 (seed coverage, changes requested), #7897 (-headless, -fixed_dt,
  -max_sim_time, -sim_result), #7898 (batch runner).

## Facts checked before planning (FSO master ff8b9fb0c5)
- Single player with -seed reseeds Random at level init but does not refill the static random table:
  init_semirand() runs only in multiplayer (freespace.cpp:1110-1120); the table is filled once at ai_init
  from a time()-seeded Random (freespace.cpp:1946, aicode.cpp:1017); AI code reads it 20 times
  (static_rand*). One-line engine fix; goes in the FSO issue.
- -threads defaults to 1, which means no worker pool (cmdline.cpp:590, threading.cpp:204-213); the pool
  only parallelises collision detection. The harness records the value and passes nothing extra.
- The public repo dustinspace217/fso-harness head 426719f has the same tree as local main (empty tree
  diff); the histories are separate. Local has no remote for it.

## What is taken from each, and why
- Cloud patch: taken whole as the base, then proven on real builds (it never ran an engine).
- Gemini, taken: a `damage` wait kind with filters (target, attacker, lethal); a persisted copy of the
  event log so a crashed run still leaves its events; Lua-side math.randomseed from the session seed;
  adaptive channel polling if a measurement shows the 50 ms poll costs real time per command.
- Gemini, not taken: a `-help` preflight probe (launching the engine to read flags risks the very dialog
  it guards against; the patch's binary string scan answers the same question without running it);
  `-threads 1` (already the default, see above); hardlinked VP workspaces (the shadow folder already uses
  symlinks, so a session copies nothing).
- Gemini Phase 2 (headless backend, fixed step, sim_result, frame barrier): built against a local build of
  #7897's branch, behind the feature scan, so it switches on by itself once upstream merges it.

## Phases
1. Prove the patch: engine tier (`bounded-run pytest -m engine -p no:xdist`) and the handoff's smoke list
   on a fresh master build and 26.2.0. Fix what breaks. Record new engine facts in the probe-results doc.
2. Harness additions (the Gemini items taken above), each with tests.
3. Headless backend against a local #7897 build: display="headless", -fixed_dt, -sim_result read back,
   then the frame-barrier step. Measure memory, GPU use and wall time against the weston and xvfb cells.
4. Issues: harness issue (engine-blocked items) on dustinspace217/fso-harness; FSO upstream issue text
   (Semirand reseed, #7893/#7897 dependencies, wall-clock timers, render-side random draws) drafted for
   Dustin's approval before anything is posted.

## Reviews
Full QA once the code of phases 1-2 is complete (HIGH-RISK: long-lived bridge state, event buffers,
held commands, an on-disk cache): code-reviewer, test-analyzer, state-lifetime-auditor with the challenger
brief, mutmut on the touched Python, cross-family pass after Phase C. Phase A and B go to this repo's
Discussions. Phase 3 gets its own full QA.

## Deviations
- Phase 1 found a bug the cloud tests could not: the bridge required type(engine) == "table", but the
  engine's `engine` library is userdata (probed: "userdata / function"), so no hook installed on a real
  engine and the damage ledger, deaths, arrivals and departures never logged. Fixed; the Lua test stub is
  now userdata too, so the old check fails 8 tests.
- Engine tier failure test_sandbox_engine (the sandbox shows /home and the home folder, but not .ssh or .cache)
  fails the same way on main: pre-existing, TRACKED; likely the parent folders of an engine binary that
  lives under /home. To check during QA.
- Phase 2 added a `bridge_info` CLI verb and MCP tool: the hook status it reports was reachable only
  from Lua, which is how the hook-install bug hid. Not in the Gemini list; it is the observation that
  would have shown that bug in one call.
- Poll measurement: against a fake bridge answering within one 60 fps frame every command cost the full 50 ms (the first look
  always comes before the reply), not the 25 ms average assumed when the item was planned. Reply looks
  now double from 2 ms to 50 ms: mean 50.3 -> 13.6 ms, p95 30.5 ms. A slow reply still settles at one
  look per 50 ms. Real engine (SM1-01 on Xvfb, after the change): mean 41 ms, p95 64 ms per call; no
  before-number was taken on the engine, and an Xvfb frame is longer than 16 ms, so most of that is
  the engine's frame, not the poll.
- Real-engine smoke of Phase 2 (master-based 26.3 build, MVPS-5.0.3, SM1-01, seed 4242): damage wait
  met on the first hit and on `lethal=1`; a bad filter refused with exit 2; `events` after stop read
  79 records from disk; two seeded launches gave the same first Lua draw (221584).
- CI: windows-unit had failed on main since 426719f in test_compare_runs_default_to_xvfb (the test
  assumed a Linux host); the test now pins platform.NAME, red/green checked with NAME forced to
  windows.
- Damage wait reads its own per-hit record (the newest 256 hits), not the event log: the log carries
  per-second totals, which would meet a wait up to a second late.
- Stopped sessions: `events` reads the bridge's on-disk copy when the engine is gone, flagged
  `from_files`; the copy lags the live log by up to about a real second (issue #14: writes are
  paced by the real clock; every lua, sexp and post_event writes it first).
- QA (2026-12-06): one fix-round seat reviewed rounds 2 and 3 together instead of one each (round 2
  was committed while round 1's seat was running).
- QA decision on #2: diverge reports `comparable: false` and the sampling skew without a fixed step,
  instead of extrapolating positions (runs without a fixed step part for real within seconds anyway;
  Phase 3's fixed step makes the hash exact).
- QA finding FR1-1, probed: ba.getRealFrametime summed 189.75 s in 10.10 s of real time while paused;
  bridge deadlines use time.getCurrentTime instead.
- QA round 2 shrank the trace and events chunks to cut per-second rewrites; round 6 reverted it after
  measuring (a 60-line chunk rewrite 0.063 ms vs 0.056 ms for 20 lines; the per-frame command listing
  0.025 ms with a few files vs 0.95 ms with 2,440): fewer, larger files cost less.

- **QA rounds 9-15, scope (other; written at the round 15 takeover, 2026-12-06).** The PR was +1880 code
  lines as pushed; fourteen fix rounds added +752. Rounds 10-14 answered a reviewer's inference that
  packed AppImages are a harness use case (Dustin: "I have never been asked or thought about appimage
  releases in the context of this harness"), then extended an AppRun fix to crash_report, --sound, the
  api_docs cache and argument checks, which predate this PR. Round 15 (84a5e08) reverts those four
  round-14 extensions and tracks them as DEF-Q-05. What stays from that line of work: the feature
  scan reads the engine a release's AppRun starts (08c8e0f; a release run the usual way gets the seed
  and hooks), with round 14's two hardenings of that lookup; and the rounds 10-12 handling of a file
  the scan cannot read (hooks left out, a seed only when one is given, the Python-side refusals,
  compare's warning, the repeatability note), which is reviewed and now applies only to a packed
  AppImage or a wrapper script (its simplification is DEF-Q-06). Rule for the remaining rounds: code
  only for a defect in a feature this PR adds; anything else is recorded, not built. Effect on
  function: an AppRun session's crash_report, --sound and argument handling behave as they did before
  this PR; and against 08c8e0f, a wrapper script NOT named AppRun with one engine in bin/ and no
  recognisable exec line is no longer scanned through that engine (it reads as unscanned: hooks off,
  a seed only when given), since such a script may start some other engine.

- **Cleanup PR for issue #18 (scope-change, 2026-12-06).** The PR is partial by the head's choice
  and does not close issue #18. Of the issue's items, an Architect scope audit before any code
  returned FLAG-TO-USER: two are pure redundancy and one is a small defect (built here), two change
  behaviour on configurations never run here (not built), and the small items stay listed. Built: the Python hook pre-checks are deleted (the bridge
  refuses the same requests itself, for every sender); the bin/ guess in features.engine_file and
  its test helper are deleted (a script without the AppRun exec line reads as unscanned); and a
  requested --seed that the launch does not pass is named in the launch warnings (FB-7). Not built,
  by the head's ruling under Dustin's "too much bug introduction through scope creep": removing the
  unscanned handling (it would reverse DEF-Q-04's recorded behaviour for a packed AppImage) and
  replacing the events cap marker with ready.json's events_next (a different signal with a lag the
  reader would have to learn). Both stay as they are, working and reviewed, under DEF-Q-06. Effect on
  function: (1) a request that needs a missing hook is still refused with exit 7, but by the bridge:
  the refusal needs a bridge frame (while the bridge is not taking commands the request ends as a
  withdrawn timeout and is refused on the retry), a refused advance is now written to the journal
  (outcome "refused", skipped by replay), the bridge's other refusals (not in a mission, a dialog)
  come first, and the hint is "see bridge_info" instead of the Python hints; (2) an AppRun with no
  recognised exec line and exactly one engine in bin/ now reads as unscanned (the nine engine
  AppRuns on this machine all carry the exec line); (3) a new line in the launch warnings when a requested seed is
  not passed; (4) two comment-only edits change the bridge's content hash, so the first launch after
  this lands reinstalls the bridge, which is refused while any harness session is still running.
  game.damage_condition lost its unused session argument. Accepted residual, tracked
  in issue #20: the bridge's `check` command (the polling fallback of wait_for) does not refuse a
  damage condition without the hook; no session this fsoctl launches reaches that fallback.

## Appendix: Deferments originated in Phases 1-2 (QA of PR #1)
- **DEF-Q-01** · found by CR-15 and SL-14 (converged), sharpened by FR2-3/FR3-4 · decided at 8e1c787 ·
  defer target: indefinite (issue #14) · MEDIUM · The bridge lists its channel folder every frame to
  find command files, and the folder also holds the trace and events chunks, so each chunk file adds a
  stat per frame (0.95 ms per frame at 2,440 files on a 26.3 build; at the caps of 240 + 200 files
  about 0.2 ms); diverge also loads whole traces into memory. Why deferred: the measured cost at the
  caps is small next to a frame, and the root fix moves files the bridge and fsoctl both depend on.
  Fix direction: output chunks in a folder the per-frame listing does not scan, or poll for the next
  expected command file by name; stream diverge. Obsolete when the channel layout changes or the
  bridge stops listing per frame. Signal: the listing probe in the QA folder, frame_stats with
  poll_events on vs off.

- **DEF-Q-02** · found by WP-4 (whole-PR seat) · decided at round 9 · defer target: Phase 3 · LOW ·
  The per-second trace runs in every session, but diverge can only call two runs comparable with a
  fixed step (-headless -fixed_dt, FSO #7897), which no current build has. Why deferred: Phase 3
  brings the fixed step, and the trace still shows roughly where unfixed runs part; its rewrite cost
  was measured small. Fix direction: turn the trace on only for fixed-step sessions, compare and
  replay, or by switch. Obsolete if Phase 3 makes every harness session fixed-step.

- **DEF-Q-03** · found by FR6-1 (fix-round seat after round 9) · decided at round 10 · defer target:
  indefinite (proposal to Dustin) · MEDIUM · A Linux release or nightly AppImage keeps its engine in a
  compressed squashfs, so the feature scan finds none of its strings: the launch keeps its seed but
  runs with every optional hook off (no deaths, arrivals, messages or damage in events), and says so
  in repeatability and hooks_status. Fix direction: scan the engine inside the AppImage (unsquashfs
  with the runtime's offset, or the runtime's --appimage-extract into the cache), cached by the
  AppImage's key. Obsolete if the harness only ever launches unpacked engines.

- **DEF-Q-04** · found by FR8-3 · decided at round 12 · defer target: Dustin's call · MEDIUM · On a
  build fsoctl cannot scan (a Linux release AppImage), round 11 passes -seed only when the caller
  gives one, because an engine older than 23.0 packed as an AppImage lacks -seed and would stop on
  a dialog. Cost on users: a plain launch of a current AppImage (the default Linux build) is now
  unseeded by default, so its runs do not repeat. compare and replay still pass a seed (they make
  it explicit). Options: keep the seed by default and rely on the documented 23.0 floor (round 10),
  or keep round 11's rule. Obsolete if DEF-Q-03 (scanning inside AppImages) lands.
- **DEF-Q-05** · found by FR10-1/-2/-5/-6 and FR11-1..-6 (fix-round seats after rounds 13 and 14) ·
  decided at 84a5e08 · defer target: its own PR (indefinite; issue #17) · MEDIUM · For a session started through
  an unpacked release's AppRun (all pre-existing): crash_report never finds the core dump (the dump
  records the engine's path, the session the script's); --sound is refused (ldd of a script); AppRun
  passes $@ unquoted, so a value with a space is split, and its own path may not hold a space; the
  api_docs cache is keyed on the script's bytes; qtFRED's AppRun is not recognised. Why deferred:
  round 14 fixed four of these by substituting features.engine_file for the launched path, and its
  reviewer showed that premise false (the identity is the engine file PLUS AppRun's LD_LIBRARY_PATH,
  taken at launch: on release 26.2.0 ldd without it resolves the system libopenal 1.24.2 while the
  engine loads the bundled 1.23.1). Fix direction: record the engine identity (resolved engine path
  and the loader environment the script sets) in the session at launch; crash, sound and docs read
  it; refuse or quote arguments by what the script does with $@. Detection today: --sound refuses
  loudly; crash_report returns core None; the guide names the argument, path, sound and crash limits
  (the docs cache key and qtFRED's AppRun have no signal). Obsolete if release builds stop being run
  through AppRun.
  UPDATE (issue #17): done, by starting the engine with the script's library folder instead of
  teaching each part about the script. A changed script is still run, with a launch warning.
- **DEF-Q-06** · found by FB-3, FB-4, FB-6, FB-7, FB-8 (Fable seat on rounds 9-14) and FR12-4/-5/-6 ·
  decided at round 16 · defer target: one cleanup PR after PR #1 merges (issue #18; Dustin, 2026-12-06,
  to "after this PR merges, one cleanup PR for issue #18": "Agreed") · LOW · Code that later fix
  rounds made redundant, all correct as written: the Python hook pre-checks (the bridge refuses the
  same requests); the unscanned tri-state; the events cap marker (ready.json's events_next answers
  it); the bin/ guess in features.engine_file, its name gate and its test helper; a requested seed
  that is not passed is not named in warnings. Why deferred: deleting it inside PR #1 opens new
  diffs to review in a PR whose fix rounds kept adding surface. Obsolete when #18 is done.
  UPDATE (cleanup PR): the Python pre-checks, the bin/ guess with its helper, and the dropped-seed
  warning are done there. Still open under this ID, with no need shown yet: the unscanned handling
  and the events cap marker (see Deviations); revisit only if either causes a real problem.
- **DEF-Q-07** · found by CR-2 and TA-7 (converged; review of the cleanup PR) · decided at 714974b ·
  defer target: indefinite (issue #20) · LOW · The bridge refuses a damage condition without the On
  Ship Damage hook in H.claim_cond, which `wait` and `advance` call; the `check` command (the polling
  fallback of wait_for) does not, so on that path a hook-less damage wait would poll to a timeout
  (exit 5) where it used to be refused by the deleted Python check. Why deferred: no session this
  fsoctl launches reaches the fallback (launch writes `hooks` and `observe` together; a launch against
  an out-of-date bridge is refused), and the fix is bridge behaviour, outside a deletion-only PR. Fix
  direction: put the hook test in the damage check itself. Revisit when the polling fallback or the
  observe level changes. Obsolete if the fallback is removed.
  UPDATE (issue #20): done as the fix direction says; H.claim_cond no longer tests the hook, because
  `wait` and `advance` evaluate their condition once before they start anything.

## Deferments register
| ID | Severity | Title | Defer target | Status |
|---|---|---|---|---|
| DEF-Q-01 | MEDIUM | Per-frame listing stats output chunks; diverge loads whole traces | indefinite (#14 closed 2026-12-19 by paced writes; these two parts remain) | open |
| DEF-Q-02 | LOW | Trace runs in every session though only fixed-step runs compare | Phase 3 | open |

### Resolved
| ID | Severity | Title | Resolved by |
|---|---|---|---|
| DEF-Q-06 | LOW | Unscanned handling and events cap marker could be simpler | closed with issue #18 on 2026-12-06: both are kept on purpose (they work, and removing either changes behaviour on configurations that have not been run); the small leftovers are issue #31 |
| DEF-Q-07 | LOW | Bridge `check` does not refuse a hook-less damage condition (unreachable fallback) | this change (issue #20): the hook test sits in H.damage_check, which `check`, `wait` and `advance` all evaluate through. A session started by an older fsoctl runs the older bridge and is not changed by it |
| DEF-Q-08 | LOW | CI never runs the MCP self-test | 057910a (#30): the Linux and Windows jobs run the setup script and a missing venv fails there |
| DEF-Q-03 | MEDIUM | AppImage engines cannot be scanned | 08c8e0f: the feature scan reads the engine a release's AppRun starts; release builds run unpacked through AppRun, the way they have been run here. The other AppRun gaps were DEF-Q-05 (resolved, issue #17) |
| DEF-Q-05 | MEDIUM | AppRun sessions: crash_report core match, --sound, unquoted arguments, docs cache key, qtFRED AppRun | issue #17: the harness does what an unchanged AppRun does and starts the engine itself (fsoctl/release.py). Residual: the feature scan is still read from disk again after the launch (`launcher._repeatability`) |
| DEF-Q-04 | MEDIUM | Default seed on unscanned builds | 08c8e0f: the harness's release path (an unpacked AppRun) is scanned, so it keeps its seed (Dustin, 2026-12-06: "I want you to be able to continue using the harness as you have been"). Accepted residual: a packed AppImage stays unscanned and gets a seed only when one is given (Dustin, same day: "I have never been asked or thought about appimage releases in the context of this harness") |
