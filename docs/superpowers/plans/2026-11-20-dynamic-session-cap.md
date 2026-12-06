# Dynamic session cap: size concurrent sessions to the machine

## Status (updated 2026-11-20)
Phase: 0 of 4 (plan approved 2026-11-20: "4. Yes."; deferred the same night)
Done: plan
Next: Task 1 (measure what one session costs) when the owner picks it back up
Blocked: deferred by the owner ("Session cap can be deferred for now.")

## Goal (quoted)
Dustin, 2026-11-20: "We need to make sure to not crash users' computers. In fact, when first setting
up the harness, can we make the agent using the harness check system resources, and dynamically
program the max number of concurrent cells based on available system resources?" Then, on the
recommendation to compute the cap at each launch rather than once at setup: "Your recommendation on
setting the cap is good." and "Open item: plan it."

## What exists today (read 2026-11-20)
- `launcher.DEFAULT_MAX_SESSIONS = 3`, overridable with `FSO_HARNESS_MAX_SESSIONS`; `check_capacity`
  counts every session whose scope is not gone and refuses at the cap (EXIT_REFUSED). Runs under
  launch.lock.
- `scope.room_for_engine()`: refuses when MemAvailable minus a desktop reserve is below a floor. Per
  launch, not aggregate (DEF-QA-02): engines started close together each read the same number.
- Each session's scope gets MemoryMax = a share of MemAvailable at launch (bounded-run style).
- `display.choose`: video-memory floor 3 GB plus 1 GB per live GPU session; OpenGL falls back to
  Xvfb, Vulkan is refused.

## Design
Compute the cap at every launch, under launch.lock, from what the machine has right now:
- RAM: `(MemAvailable - desktop reserve) / per-session RAM` + sessions already live, with the
  per-session figure from Task 1 (the larger of retail and heavy-mod peaks, per build type: a Debug
  engine costs more).
- CPU: `(cores - 2) / per-session CPU` (the workspace rule keeps two cores for the user), with the
  per-session figure from Task 1 (software rendering on Xvfb costs far more CPU than Weston).
- Video memory: unchanged, already per launch in display.choose.
- The cap is the smallest of these; `FSO_HARNESS_MAX_SESSIONS` still overrides it when set (the
  harness says so in the launch warnings). The refusal names the limiting resource and its numbers.
- A read-only verb, `fsoctl capacity` (MCP: `capacity`), prints the numbers and the cap it would
  use now, so an agent setting up the harness (the owner's "when first setting up") sees the budget
  before it plans a matrix of cells, and AGENT-GUIDE tells agents to run it first.
Why per launch, not a number written at setup: free RAM, CPU and video memory change with whatever
else the owner runs (games, builds, other sessions), so a setup-time number goes stale.

## Tasks
1. Measure (no code change): retail SM1-01 and one heavy mod (Event Horizon SF_EH), Release and
   Debug, on Weston and on Xvfb: peak RSS of the scope, mean and peak CPU, over a 2-minute flight.
   Record in docs/research (probe results). Bounded runs, one session at a time.
2. Implement `capacity()` in launcher (or a small module), use it in check_capacity; the verb and
   MCP tool; the refusal text. Unit tests with stubbed MemAvailable / cores / per-session figures.
3. Docs: README (limits), AGENT-GUIDE (run `fsoctl capacity` before planning cells), CLAUDE.md
   load-bearing line, plan deviations.
4. QA: ELEVATED (launch gate: code + test seats, plus state-lifetime for the aggregate count),
   mutation on the new function, engine tier.

## Risks the owner should know
- The per-session figures come from two mods; an unusually heavy mod can exceed them. The RAM
  ceiling per scope still stops one session from taking the machine, and the per-launch RAM check
  stays.
- A computed cap can be lower than 3 on a small machine (refusing launches that work today) or
  higher on a big one (more sessions than today).
