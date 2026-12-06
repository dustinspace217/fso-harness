# Repeatability, observation and lighter runs (2026-12-05)

## Status (updated 2026-12-05)
Phase: 2 of 4 (harness additions)
Done: cloud patch on PR #1; unit tier 2024/32 skipped/0 failed; engine tier 67 passed, 1 pre-existing failure; smoke of every new verb on a master build; hook-install bug found and fixed
Next: the Gemini items taken (damage wait kind, persisted event log, Lua randomseed, poll measurement)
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
