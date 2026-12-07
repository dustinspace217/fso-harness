<!-- Draft for an issue on dustinspace217/fso-harness. Filed when GitHub access is connected. -->

# Title

Repeatability and observability items blocked on engine changes

# Body

The harness side of the 2026-12-05 repeatability/observability work is in (seeded launches,
reply stamps, held replay, `wait`/`advance`, event log, damage ledger, `sitrep`, `summary`,
state trace and `diverge`). These items cannot be done without engine changes. The upstream
to-do lists them for FSO (link the FSO issue here once filed).

- [ ] **Exact replay.** Blocked on a fixed timestep: FSO PR #7897's `-fixed_dt` for headless
  runs, and the same for rendered runs. Until then `replay --align time` holds each action until
  its recorded mission time, but frame times still come from the wall clock and runs drift.
  When it lands: launch with `-fixed_dt` and replay with `--align frame` (frame counts are then
  exact), and expect `diverge` to report no divergence for the same seed.
- [ ] **Headless sessions.** Once #7897 is merged: add a `--headless` launch (no display server,
  no screenshots), pass `-max_sim_time`, and read `-sim_result` into `summary` (the field shapes
  already match). `features.py` already detects these flags and the launch reports
  `repeatability.level: "fixed_step"` when they are passed.
- [ ] **Waits in simulated time.** Under headless fast-forward, wall-clock budgets (`wait_for`,
  `advance`, held replay commands: "mission seconds x 10 + 30") are far too loose. Base them on
  simulated time when `-fixed_dt` is in use. Needs #7897.
- [ ] **Batch runs.** Integrate FSO PR #7898's batch runner as a harness verb once its output
  format is settled.
- [ ] **Full seed coverage.** Same seed, different AI today because of: the static random table
  (refilled only for multiplayer; one-line engine fix proposed upstream), `RandomRange` and
  shuffles (FSO PR #7893), and render-path draws sharing the AI's stream (separate cosmetic
  stream proposed upstream). The launch's `repeatability.notes` says so. Update them as each
  fix lands (features.py can detect a fix by a new flag or hook name, if it adds one).
- [ ] **Event and goal change hooks.** Replace `poll_events` (up to two sexp evaluations per event per
  mission second: all of them on a run's first look, then 100 a look, going round) and the per-second goal poll, when the engine has the
  hooks.
- [ ] **Hook detection without scanning the binary.** Switch `features.py` to a non-fatal
  `engine.hasHook` (or a non-raising `addHook`) when one exists. Keep the scan for older builds.
- [ ] **Idle cost of a paused session.** `advance` leaves the game paused between agent turns.
  Until the engine sleeps while paused (headless), a paused session still costs its full frame
  loop.
