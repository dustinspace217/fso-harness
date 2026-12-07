<!-- Draft for an issue on scp-fs2open/fs2open.github.com. Needs Dustin's approval before posting
     (CLAUDE.md, Etiquette). No Claude trailer upstream. Source line numbers are from master at
     ff8b9fb0c5 (2026-12-05). -->

# Title

Test-harness integration to-do: repeatable seeded runs, cheaper runs, and in-game observability

# Body

[fso-harness](https://github.com/dustinspace217/fso-harness) drives FSO and qtFRED headlessly
for automated playtesting and regression testing (an LLM agent or a script launches a mission,
acts through a Lua bridge mod, and reads results). BTawaifi's run-control PRs were written so the
harness could build on them. This issue lists what would make those runs more **repeatable**,
**cheaper**, and **easier to observe**. It splits the list into the engine changes the harness
cannot make itself, and the harness-side work already done on top of current master.

Already merged and used: #7894 (On Ship Damage hook; the harness keeps a per-run damage ledger
from it), #7895 (afterburner cooldowns on the mission clock), #7896 (no focus pause under
`-noninteractive`), #7957 (subsystem `__eq`).

## Engine changes

### Repeatability

- [ ] **Refill the static random table when `-seed` is given in single player.**
  `game_init` seeds `util::Random` from `time()` (`freespace.cpp:1946`), then `ai_init` fills
  `Semirand[]` from that stream (`aicode.cpp:1017`, `staticrand.cpp:20`). `game_level_init`
  reseeds `util::Random` from `-seed` (`freespace.cpp:1118-1119`) but calls `init_semirand()`
  only in the multiplayer branch. So every `static_rand()` consumer (much of the AI's per-object
  "randomness") still differs between two runs with the same `-seed`. A one-line fix: call
  `init_semirand()` after `Random::seed(Cmdline_rng_seed)` as well.
- [ ] **Land #7893** (seeded `RandomRange` seeder and shuffles). The `RandomRange` seeder is
  drawn once from `std::random_device` (`utils/Random.cpp:13`), and several shuffles build a fresh
  `std::mt19937(std::random_device()())`: firing-pattern firepoints (`ship.cpp:10829, 11416,
  13168, 13455-13473`), asteroid split debris (`asteroid.cpp:1903`) and shuffled message senders
  (`sexp.cpp:15685`). None of these follow `-seed` today.
- [ ] **Give presentation-only draws their own random stream.** Rendering and HUD code draws
  from the same `util::Random` stream the AI uses (`render/3ddraw.cpp`,
  `nebula/neblightning.cpp`, `nebula/volumetrics.cpp`, `hud/hudartillery.cpp`,
  `hud/hudmessage.cpp`, `graphics/opengl/gropengldraw.cpp` among others). The number of frames
  drawn depends on the wall clock, so it shifts the AI's sequence even with a fixed seed. A
  separate cosmetic stream, for the draws that are only presentation, would make simulation
  results independent of frame rate and renderer. Each call site needs checking first, because
  some draws (lightning, artillery) may also affect gameplay.
- [ ] **Fixed timestep beyond `-headless`.** #7897's `-fixed_dt` is what makes a run exactly
  repeatable. A rendered run that also simulates at a fixed `dt` (and draws as fast as it can)
  would make screenshot comparisons and replays exact as well.
- [ ] **Expose run control to Lua**: read-only `fixed_dt`, `max_sim_time` and the seed in use
  (e.g. `ba.getRngSeed()`), so a test can report what it ran under without parsing the command
  line.

### Efficiency

- [ ] **Do not spin while paused or in a menu under `-headless`** (sleep, or cap the loop rate).
  The harness pauses the mission between agent turns, so paused time is most of a session's wall
  time.
- [ ] **Settle the result format of #7897/#7898** (`-sim_result` schema, batch output). The
  harness's `summary` command already answers in the shape of `-sim_result` schema 1, so a
  harness run and an engine batch run can be read by the same tooling.

### Observability

- [ ] **A hook for event status changes** (e.g. `On Event Status Changed`, with the event's name
  and its old and new status). The harness tests events with up to two sexp evaluations per event per
  second (all on a run's first look, then 100 a look, going round, so a change can be seen late); a hook would be exact and cost nothing between changes. Goals
  already have one (`On Mission Goal Status Changed`, `scripting/global_hooks.cpp`, with the
  goal's name, type and new state); the harness can subscribe to it on builds that have it.
- [ ] **Feature-detect hooks without a fatal error.** `engine.addHook` with a name the build
  lacks raises `LuaError` (`scripting/api/libs/engine.cpp:48-50`), which ends a
  `-noninteractive` session. So the harness finds hook names by scanning the engine binary for
  the string literal. A non-fatal query (`engine.hasHook(name)`, or `addHook` returning false for
  an unknown name, as its documentation already says it can) would let any mod degrade
  gracefully on older builds.

## Harness-side work (done; listed for context)

These need no engine change and are implemented in fso-harness against current master:

- A single-player launch passes `-seed` on a build that has the flag (random unless the caller
  gives one) and records it; replay and
  A/B compare reuse it. The launch reports how far a rerun can match on that build: the harness
  reads which run-control flags (`-seed`, `-headless`, `-fixed_dt`, ...) the binary has.
- Bridge-side `wait` (tested every frame) replaces 4 Hz polling, and `advance` runs N mission
  seconds (or until a condition or interrupt) and then pauses.
- An event log (deaths with killer and weapon, arrivals, departures, subsystems, messages,
  damage, goal and event changes, collisions, state changes), each stamped with gameplay frame
  and mission time. Also a situation report and a damage ledger. Hooks are subscribed only when
  the build has them.
- Every reply says the frame and mission time the command ran at. Replay holds each recorded
  action until that mission time.
- A per-second hash of every ship's position, hull and shields, plus goal states, is written as
  a trace. Comparing two traces gives the first second at which two runs differ.
