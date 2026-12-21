# Probe results (Task 1), 2026-10-12

Engine: a release build (26.1.0, OpenGL + Vulkan) and a debug build
(26.1.0 debug, with qtFRED). Data: retail FS2 + `MVPS-4.7.3`. Mission `SM1-01.fs2` (command briefing +
briefing). Every run on a private Xvfb with a private preferences folder; the probe mod and the engine's
working directory live in a **shadow game folder** (symlinks to FS2PATH's directories and `.vp` files),
so nothing was written into the user's game folder.

Scripts: `probes/run_probe.sh` (engine), `probes/fred_ocr_probe.sh` (qtFRED). Probe table:
`probes/probe_mod/data/tables/probe-sct.tbm`. Lua API reference generated from this build:
`docs/research/scripting.lua` and `docs/research/sexps.html`.

Verdicts: CONFIRMED (works as the spec says), DIFFERENT (works, but by another detail the owning task
must use), UNTESTED (with reason). No result contradicts an approved spec mechanism, so no Proposal
was needed before any owning task.

## 0. Generating the API reference (`-output_script_lua -output_script_json -output_sexps`)
CONFIRMED with a change of location. The engine wrote all three files within 3 s and kept running.
FS2PATH already held a `sexps.html` (273,424 bytes, 02:19 today, origin not provable), and the plan's
`rm -f` would have deleted it, so the run used a shadow folder instead; the engine loaded retail data
through the links and wrote the outputs beside them; FS2PATH's file was untouched (mtime checked).
**Consequence for Task 19:** the shadow-folder approach works. `shadowdir.make` must link only
directories and `.vp` archives, never loose files: a link named `sexps.html` would let the engine's
write follow it into FS2PATH.

## 1. dkjson, loadstring, cf.listFiles
CONFIRMED. `require("dkjson")` returns a table; `loadstring` is a function; `cf.listFiles("data/cache",
"*.log")` returns a table. `cf.renameFile(Current, New, Path)` exists with that argument order.

## 2. Popups (spec risk 3) — DIFFERENT
First run: the "new settings file" popup closed, but the NEW USER TIP popup stayed up forever and
blocked `-start_mission` (the tip is shown inside main-hall init, before the start-mission check).
Root cause, `code/popup/popup.cpp:940-990`: `hv.Submit(n)` sets `choice` and `done`, but unless the
hook declares an override, the popup then runs `popup_process_keys`, which overwrites `choice` with
`POPUP_NOCHANGE` (100). The tips loop (`playermenu.cpp:1459`) repeats while the result is > 0, so it
shows the tip again every time. A single-button popup survives this by accident.
**Mechanism to use (Task 8):** answer a popup by calling `hv.Submit(n)` AND returning true from the
hook's `+Override:` block on that frame only (set a flag in the hook, read-and-clear it in the
override). With that, every popup in the run closed. Hook variables available: `hv.Text`, `hv.Title`,
`hv.Choices` (nil for these popups), `hv.IsDeathPopup`, `hv.Submit`.
Possible upstream report (Dustin's call, later): `Submit` without override is silently ignored.

## 3. Pilot creation and selection (spec risk 2)
- Create: DIFFERENT detail. `ui.PilotSelect.createPilot(callsign, is_multi, copy_from?)` and
  `selectPilot(callsign, is_multi)` need the `is_multi` argument: `createPilot("ProbePilot", false)`
  returned true; `selectPilot("ProbePilot", false)` moved to `GS_STATE_MAIN_MENU` the next frame.
- A fresh preferences folder shows a "new settings file has been created" popup in pilot select
  first; it is answered like any popup.
- Existing pilot: CONFIRMED. With the pilot files copied into the prefs folder and `-pilot ProbePilot`,
  the engine went straight to `GS_STATE_MAIN_MENU` at frame 1 (no chooser).

## 4. Skipping the command briefing and the briefing (spec risk 1)
CONFIRMED. In `GS_STATE_CMD_BRIEF`, posting `GS_EVENT_START_BRIEFING` returned true and the next
state was `GS_STATE_BRIEFING`. Five frames into the briefing, `ui.Briefing.commitToMission()`
returned `COMMIT_SUCCESS` and the mission started (`GS_STATE_GAME_PLAY`). `mn.isRedAlertMission()`
was false for SM1-01 (red-alert path not exercised).
Order note: `On Frame` can run in a new state before that state's `On State Start` hook is logged,
and both fire. The probe drove the switches from `On Frame` (polling the state name); that is the
proven path.

## 5. In-mission state
CONFIRMED. In `On Frame` during play: `hv.Player` is the player ship (`Alpha 1`, hitpoints 290),
`#mn.Ships` 6, `#mn.Goals` 1 (`isGoalSatisfied` 2 = incomplete), `#mn.Events` 62 with names.
`mn.getMissionFilename()` returns the name without extension (`SM1-01`).

## 6. Flying (pitch, heading, throttle, fire) — DIFFERENT
- Writing `ba.getControlInfo()` fields from `On Frame` alone does nothing (pitch 19 → 19).
  The engine only copies Lua control values after `ba.setControlMode(FLIGHT_CONTROL_LUA_FULL)`
  (`playercontrol.cpp:1139`). With that set, 60 frames at `Pitch = 1, Forward = 1` changed pitch
  19 → 35 (OpenGL) and 19 → 58 (Vulkan). Restore with `ba.setControlMode(FLIGHT_CONTROL_NORMAL)`.
- Firing: in the Lua control modes the fire counts are not copied (enum doc: "Weapon firing inputs
  are not affected"), and continuous buttons like FIRE_PRIMARY are read from hardware in
  `check_control`, so `ci.useButtonControl(-1, "FIRE_PRIMARY")` fires nothing. `hv.Player:firePrimary()`
  works: 16 player shots in flight after 30 frames (returns 0 while the weapon is cycling).
  `fireSecondary()` and `fireCountermeasure()` exist with the same shape.
- The button-control functions are plain functions, not methods: `ci.useButtonControl(...)`,
  `ci.getButtonControlNumber("FIRE_PRIMARY")` (= 17). Calling them with `:` raises a Lua error.
**Mechanism to use (Task 12):** set FLIGHT_CONTROL_LUA_FULL for the duration of a `pilot` command,
write Pitch/Heading/Bank/Forward each frame, call `firePrimary()` / `fireSecondary()` /
`fireCountermeasure()` for fire requests, restore FLIGHT_CONTROL_NORMAL when done (also on
mission end).

## 7. Time compression and pause (spec risk 4)
- CONFIRMED above 4x: `( set-time-compression 800 )` raised the average mission frame time from
  0.0185 s to 0.157 s, ratio 8.48 (OpenGL), 7.95 (Vulkan). The sexp also locks the player's own
  compression keys; `( reset-time-compression )` returns to 1x and unlocks (sexps.html).
- CONFIRMED pause: posting `GS_EVENT_PAUSE_GAME` moved to `GS_STATE_GAME_PAUSED`; `On Frame` keeps
  running while paused; posting `GS_EVENT_PREVIOUS_STATE` from there returned to play.
- `ba.getFrametimeOverall()` read 0 in every hook, so the bridge has no usable real-time clock;
  wall-clock comparisons are made on the Python side.

## 8. Vulkan session (spec risk 5)
CONFIRMED. Same probe with `-vulkan` and `VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/nvidia_icd.x86_64.json`:
identical state sequence, pilot, briefing skips, control, compression, pause; `import -window root`
captured the in-mission frame. (Which renderer actually ran is checked per launch from the loaded
libraries in Task 7; it was verified for this binary earlier today in the headless README.)

## 9. Errors and crashes in a debug build (spec risk 7)
- CONFIRMED: `ba.error("probe deliberate error")` under `-noninteractive` printed `Error: probe
  deliberate error` with a backtrace to stdout and to `<prefs>/data/fs2_open.log`, then the engine
  aborted (status 134, SIGABRT). `coredumpctl list` showed the core as present, size 683 MB.
  **Consequence for Task 18:** never copy the core into the run folder; read it in place
  (`coredumpctl debug <pid> --debugger-arguments=...` or gdb on `coredumpctl`'s path).
- NEW finding: in the debug build, `cf.openFile(name, "a", path)` on an existing file fails the
  assertion `raw_position == cfile->raw_position` (cfilearchive.cpp:52) and aborts. The release
  build appends silently. **Consequence for Tasks 6 and 8:** the bridge never uses append mode;
  logs are rewritten whole (bounded in memory) or written as numbered files.
- NEW finding: without `-noninteractive`, any Lua error in a hook opens a blocking error box (it
  appeared on the Xvfb, as the toolkit pinning intends). **Consequence for Task 6:** the bridge wraps
  its entire per-frame work in `pcall`, not just command handlers.
- The debug build also prints `WARNING:` lines to stdout (useful for `validate`); MediaVPs 4.7.3
  raises one at startup (legacy PSPEW spawn frequency, weapons.cpp:5104).

## 10. qtFRED error checker by OCR (spec risk 6)
CONFIRMED with details.
- qtFRED (debug) stops at startup on the MediaVPs warning box unless `-noninteractive` is passed;
  with it, the warning goes to stdout and the mission loads.
- The main window's title is the mission file name (or `Untitled`), never "FRED": find it by
  process id (`xdotool search --pid`). Default window size is small (926x351); resize it.
- No window manager: click a neutral spot (status bar) before sending keys.
- Ctrl+S on a mission whose event names a missing ship opens a window titled
  **"Pre-save Error Check"**: a severity legend (Critical Error / Error / Warning / Potential Issue,
  shown by the colour of each entry's left bar), the entry text with the offending sexp and
  `(Bad node appears to be: "Ghost 9")`, a count line `1 error(s) found.`, and buttons
  Fix and Save / Save Anyway / Cancel.
- OCR of the whole screen is noise; OCR of the dialog window alone is legible, and a 2x upscale
  fixes the remaining misreads ("Tota" → "Iota", "Joadout" → "loadout").
  Evidence: `docs/research/fred-checker.png`, `docs/research/fred-checker-ocr.txt`.
**Mechanism to use (Task 17):** find the "Pre-save Error Check" window, crop the screenshot to its
geometry, scale 2x, OCR; the count line decides clean/dirty; severity comes from the entry text
and can be cross-checked by the bar colour.

## 11. Sexp names the later tasks use
`set-time-compression`, `reset-time-compression`, `player-use-ai`, `player-not-use-ai`,
`is-event-true-delay`, `is-event-false-delay`, `is-destroyed-delay`, `get-object-pitch` exist.
DIFFERENT: there is no `is-departed-delay`; the operator is **`has-departed-delay`** (Task 13).

## 12. Shutdown
Sending SIGTERM to the engine moved it to `GS_STATE_QUIT_GAME` (it shuts down on its own path).

## 13. `mn.startMission` inverted check (research note, mission.cpp:1941)
UNTESTED: the design launches missions with `-start_mission` and never calls `mn.startMission`, so
the result could not change any task.

## 14. Startup files in the channel folder (found in Task 6's real-engine smoke test)
DIFFERENT. A `switches.json` placed in `<prefs>/fso_harness_bridge/data/cache` before launch was gone
by the first heartbeat, as was a `marker.json`; `marker.txt` and an extensionless `allow_eval`
survived. Cause, `code/graphics/opengl/gropenglshader.cpp` `opengl_purge_shader_cache_type`: when a
mod is loaded, OpenGL startup deletes every `*.json` and `*.bin` in mod cache folders (cleanup of an
old shader-cache location), before scripting's On Game Init. **Mechanism to use:** the launch-time
switches file is `switches.txt` (JSON content); command/reply files may stay `*.json` because the
harness sends commands only after the first heartbeat. Verified: with `switches.txt` + `allow_eval`
the bridge's `bridge_info` reported both. This likely also explains the spike's "commands written
during loading were lost".

## 16. Sexps outside a mission, and Lua-running sexps (Task 11 follow-up)
- In pilot select, `mn.evaluateSEXP("( true )")` and `( + 2 3 )` both returned false. Sexps have no
  meaning before a mission has been loaded, so the bridge refuses them outside a mission. After
  a mission ends its event sexps still answer for that mission (section 27).
- This build's sexps include operators that run Lua: `script-eval`, `script-eval-block`,
  `script-eval-bool`, `script-eval-num`, `script-eval-string`, `multi-eval`. A background security
  review of the Task 11 commit pointed out that `sexp` could therefore bypass `--allow-eval`; both
  fsoctl and the bridge now refuse those operators without the opt-in, and fsoctl audits them.
  Without the gate, `( script-eval-num !return 1! )` sent in pilot select left the bridge silent for
  10 s (not investigated further: the gate and the not-in-mission refusal both stop it first).

## 17. Found during the HIGH-RISK QA and its fix wave (2026-10-12)
Sources: the QA record (kept outside this repository).
- **Sexp quoting.** run_sexp turns a single `!` into `"` and `!!` into `!` before parsing
  (sexp.cpp:31241-31255); `"` is the real string delimiter. A caller value with `"` inside a
  `!name!` ends the string early. `is-event-true-delay` evaluates its delay argument with eval_num
  (sexp.cpp:19039), so an operator smuggled there runs. Probed on the debug engine: a
  `wait_for event_true` name carrying `script-eval-num` ran its Lua on a session without
  --allow-eval, then the engine aborted (SIGABRT) on the malformed remainder.
- **Sexp length.** run_sexp copies the text into a 8192-byte buffer with strcpy_s
  (sexp.cpp:31237-31239); a longer sexp is a fatal Error(), i.e. an abort under -noninteractive.
- **Lua compile errors in script-eval-num abort** under -noninteractive (seen in the SA-1 red runs:
  uncaught exception, terminate). The `lua` verb is not affected (the bridge compiles caller code
  inside pcall); a typo in a `sexp` that uses script-eval-num on an --allow-eval session is.
- **cf.renameFile's return is inverted:** false on success, true on failure (`cf_rename(...) != 0`
  with CF_RENAME_SUCCESS = 0). It is rename(2) underneath (cfile.cpp:553), so it replaces the
  target atomically on Linux. The bridge checks for the renamed file rather than the return value.
- **cf only sees indexed extensions per folder type** (cfile.cpp Pathtypes): data/scripts indexes
  .lua/.lc/.fnl only (:86), data/text indexes .txt/.net (:56). A .txt under data/scripts is invisible
  to cf.openFile; the bridge's version file lives in data/text.
- **profiling.csv covers gameplay frame flips only:** the MainFrame trace begins and ends in
  game_enter_state / game_leave_state for GS_STATE_GAME_PLAY (freespace.cpp:6232, :5572) and is
  split per flip (:3719-3720). One probe (release build, software GL, SM1-01): 207 rows summing to
  9.0 s, while mission time read just after gameplay began was already 1.79 s; mission time then
  advanced at about wall-clock speed.
- **ba.getFrametimeOverall** returns seconds (ade 'x' format converts from fix) and is a running sum
  of per-frame times from engine start (freespace.cpp:4642), not wall time.
- **Unknown names in check sexps:** mn.Events / mn.Ships indexers fall back to atoi(name), so a
  lookup by an unknown name can return a valid handle; match on the handle's .Name instead.
- **coredumpctl's `time`** is the journal entry time, which trails the crash (7 s for a 700 MB
  core); COREDUMP_TIMESTAMP holds the crash time.
- **systemd user manager on this machine:** DefaultTimeoutStopUSec=45s; a stop that times out
  leaves the scope "deactivating"; `systemctl --user kill --signal=SIGKILL` then takes it to
  inactive; DefaultOOMPolicy=stop, so a scope OOM reaches the runner as SIGTERM.
- **Mission lookup order** (cfilesystem.cpp:574-608): each -mod folder, then that folder's
  archives, before the next mod; FS2PATH and its archives last; first match wins; within one folder
  a loose file beats an archive.

## 18. Found during the SM1-01 scripted-playtest demo (2026-10-12, afternoon)
- **FSO's UI ignores a sub-frame click.** ui_mouse_process samples the left button once per
  frame and only then folds in the down/up counts (code/ui/uimouse.cpp:43-58): a press and a
  release inside one frame leave b1_status RELEASED after a RELEASED frame, so neither
  BUTTON_JUST_PRESSED nor BUTTON_JUST_RELEASED is set (:67-75). Three `xdotool click`s on the
  debriefing's Statistics tab did nothing; a press held across frames (0.9 s via drag, then 0.15 s
  via the new held click) switched the tab every time. qtFRED is unaffected either way.
- **Stopping the scope aborted the engine.** `systemctl --user stop` SIGTERMs every process in the
  scope at once, Xvfb included. Core backtrace: UI_WINDOW::process -> SDL event poll ->
  _XIOError -> exit() -> exit handlers -> SDLGraphicsOperations dtor -> XCloseDisplay -> a second
  _XIOError -> exit() -> PathRenderer dtor -> nvgDeleteTexture -> free() -> abort (SIGABRT, a
  12-34 MB core per stop). SIGTERM to the runner alone (it reaps the engine, then ends Xvfb):
  engine exit code 0, no core, scope gone in about 2 s.
- **qtFRED's save runs the error check itself** (qtfred/src/ui/FredView.cpp:433) and shows the
  dialog only when errors were found (:439-442); potential-issue checks are switched off for that
  run (:427). A save that goes through is therefore a clean check for errors, not for potential
  issues (Tools > Error Checker, Shift+H, runs those).
- **Qt popup menus and qtFRED dialogs are separate top-level windows.** `import -window <editor>`
  shows an open menu as a black box and leaves dialogs out; `import -window root` shows both. The
  Xvfb screen is the requested height + 80 px (runner._XVFB_EXTRA_HEIGHT).
- **Scripting facts used by the demo pilot:** `ba.getGameDifficulty()` is 1-based
  (Game_skill_level+1, scripting/api/libs/base.cpp:506; a new pilot defaults to index 1, Easy,
  freespace2/freespace.cpp:259); `orientation:rotateVector` maps world to ship-local; under
  FLIGHT_CONTROL_LUA_FULL, +Heading turns the nose right and +Pitch pushes it down;
  `engine.addHook("On Frame", fn)` works from the `lua` verb; `loadfile` is available;
  mission_goal has `isGoalSatisfied` (0 failed, 1 complete, 2 incomplete) and no `Status` field.
- **qtFRED ignores SIGTERM** because it starts SDL (os_init at qtfred/src/mission/management.cpp:71
  -> SDL_Init at code/osapi/osapi.cpp:424) and SDL3
  installs a SIGINT/SIGTERM handler that only posts a quit event, which a Qt app never reads. Under
  the runner-first stop it sat out the 20 s grace and ended in SIGKILL. SDL_NO_SIGNAL_HANDLERS=1
  (SDL_hints.h, SDL_HINT_NO_SIGNAL_HANDLERS) in qtFRED's environment: SIGTERM ends it in well
  under 10 s. The engine keeps SDL's handler: it reads the quit event and shuts down on its own path.
- **Negative pointer coordinates** (QA CR-4): `xdotool mousemove --window <id> -40 12` fails with
  "unrecognized option '-40'"; with `--` before the coordinates it works (a negative y landed above
  the window as expected). The game window sits at display (0,40) under Xvfb, so the top 40 px of
  the display are at negative window y.
- **Runtime limit aborted the engine too** (QA SL-1, probed): a session left to reach RuntimeMaxSec
  ended with ended_by "runtime_limit", SIGABRT and an 11.8 MB core: systemd stops the whole scope,
  Xvfb included. Fixed by letting the runner end the run at runtime_sec (engine first, Xvfb last)
  with RuntimeMaxSec = runtime_sec + 60 as the backstop.
- **FSO's double click** is two presses within 250 ms as sampled per frame (ui/uimouse.cpp:68),
  stricter than Qt's 400 ms; `click double=true` uses 0.08 s holds and gap in one xdotool process.

## 19. Found flying SM1-01 from a Lua controller (2026-10-12, evening demo)
Everything here was observed in a session or read at the cited line; "observed" means it happened
on this build (26.1.0, release, llvmpipe under Xvfb).
- **pcall does not contain API errors.** A missing index (`ba.getControlMode`; `.Name` on a
  `weapon` handle) or a wrong argument type throws `os::dialogs::LuaErrorException`; under
  `-noninteractive` it reached `std::terminate` and SIGABRT, even though the call sat inside
  `pcall` (observed 3 times: engine.log "terminate called after throwing an instance of
  'os::dialogs::LuaErrorException'"). Only plain Lua errors are catchable.
- **control_info functions take no self.** `useButtonControl` parses `"i|s"` (control_info.cpp:354),
  `getButtonControlName` `"i"` (:387), `getButtonControlNumber` `"s"` (:401). The generated docs
  present them as methods; `ci:useButtonControl(-1, "X")` passes the handle as argument 1 and aborts
  the engine (observed); `ci.useButtonControl(-1, "X")` works (observed).
- **Lua button presses.** Control names are `plr_commands` (control_info.cpp:9). With
  `BUTTON_CONTROL_LUA_ADDITIVE` the Lua bits are OR'd into the frame's button bits and then the
  merged set is copied back into the Lua buffer (io/keycontrol.cpp:1773-1777), so call
  `clearLuaButtonInfo` every frame or a press repeats. `button_info_do` runs one-shot controls from
  those bits (observed: SHIELD_EQUALIZE, INCREASE_WEAPON/ENGINE, END_MISSION all acted). Held
  controls (FIRE_PRIMARY/SECONDARY, AFTERBURNER: playerman/playercontrol.cpp:796, 898, 911) go through
  `check_control`, whose `check_control_used` reads keyboard, joystick and mouse state only
  (controlconfig/controlsconfig.cpp), so Lua bits never reach them.
- **Trigger under FLIGHT_CONTROL_LUA_FULL.** `copy_control_info` copies axes and throttle but not
  `fire_primary_count`/`fire_secondary_count` (playercontrol.cpp:1035-1055); use
  `ship:firePrimary()`, which calls `ship_fire_primary` (scripting/api/objs/ship.cpp:1655).
- **ETS taps.** Two INCREASE_WEAPON taps from 4/4/4 gave 2/2/8 (engine/
  shield/weapon index, observed); one INCREASE_ENGINE then gave 4/1/7.
- **Turn dynamics.** Desired turn rate = stick x max turn rate per axis, in the ship frame
  (physics/physics.cpp:497-498, :539); `Physics.RotationalVelocity` is that local vector
  (physics_info.cpp:149). +bank rolls the ship's right axis toward its up axis, so the target's
  on-screen angle phi = atan2(x, y) grows; bank = -k*phi rolls a target to "up" (derived from the
  axis cycle, then observed: phi held at 0.2-0.25 degrees during a hard turn in the test flight).
- **Frame rate.** The `pilot` verb applied 111 frames in 4.0 mission seconds and 229 in about 12 s
  at 1x (about 20-28 fps, software rendering). Time compression divides a frame hook's control rate
  per mission second by the same factor.
- **Player missile lock.** HUD lock needs the lock point inside dot > 0.85 of the nose
  (hud/hudlock.cpp:539) and in weapon range (:690), held for the weapon's lock time; not readable from
  Lua. `weapon.HomingObject` read the frame after launch tells whether a missile is homing
  (observed: Rockeyes "homing", Tempests "NOT homing").
- **Friendly fire** (ai/aicode.cpp:16177-16280): each friendly hit counts weapon damage divided by
  min(100, max hull / 1000) (x ship-type FF multiplier, x 1/5 if the hit ship is not your target),
  capped per burst at MAX_BURST_DAMAGE 20 (ai.h:490). Any gap over 2 s between hits subtracts the gap
  length in points; 60 s without a hit resets. Warnings above 50 (FRIENDLY_DAMAGE_THRESHOLD,
  aicode.cpp:16102); above 50 x (1 + (6 - Game_skill_level)/3) (133 at Easy) it sends "All units,
  terminate the traitor!", calls `mission_goal_fail_all()` and sets the player's team to Traitor
  (observed at about t=700 after ~830 hits on the Psamtik from a station 500-750 m off its hull).
- **Retail SM1-01 has duplicate event names** ("Return To Base" and "Protect Iota" twice each), so a
  name-based `wait_for` sees whichever comes first.
- **Hull distance.** `ship:checkRayCollision(from, to)` returns the world hit point (or nil); a
  destroyer's `Radius` (Psamtik 1609 m) is its bounding sphere, so being "inside" it is normal.

## 20. The "On Ship Collision" hook (probed 2026-10-12, session sd270dbee; live test s88406660)
- **It fires for weapon hits too.** In a dogfight it ran 84 times in a few seconds with `Self` a
  weapon, `Weapon` set and `Ship` the ship hit (Leo 2). A ship-ship contact fires it twice in one
  frame, `Ship` and `ShipB` swapped (Alpha 1 / Iota 2, then Iota 2 / Alpha 1).
- **Reading its variables is safe.** The `hv` indexer returns nil for a variable this hook did not
  set (scripting/api/libs/hookvars.cpp, ADE_INDEXER l_HookVar). `hv` is userdata, so `rawget(hv,
  k)` raises. `Ship`/`ShipB` are ship-typed (their `.Name` exists); `Self`/`Object` are
  object-typed; `Hitpos` is a vector (no `isValid`).
- **Hitpos is the world contact point.** A nose-on ram read (0, -6, 1) m in the player's own axes.
  A 61 m/s ram cost 8 hull points; head-on contacts in the live test cost about 2%.
- **A freighter early in SM1-01 moves at about 52 m/s**, so a straight run at its centre misses;
  stage contacts head-on in its path.
- **Grinding fires it every frame** (QA SLA-1/CR-1, source): an overlapping pair is re-tested each
  frame with no cooldown (collideshipship.cpp:1525/1541 `next_check_time = timestamp(0)`), so the
  bridge counts a contact when it STARTS (nothing of that object touched us the frame before).
- **Not every contact reaches the hook** (source): debris and asteroid contacts with impulse below
  0.5 return before it (collidedebrisship.cpp:110-111, :308-309); prop contacts only ask the hook
  whether it overrides and never run it (collideshipship.cpp:1664-1690), so they never reach a
  handler that does not override. All run sites pass Hitpos (collideshipship.cpp:1421/1433,
  collidedebrisship.cpp:193/380).
- Bridge (fsoharness-sct.tbm `$On Ship Collision`): player contacts without Weapon/Beam, counted on
  contact start; `pilot` stops on a new one; `state` and `wait_for collision` report it. Engine
  runs: the live-test record kept with the QA record outside this repo (one mission,
  one freighter; rows say which cells ran).

## 21. Multiplayer: pilot, join screen, private network (plan Tasks 1-2, 2026-10-12)

### 21.1 Multiplayer pilot and join-screen entry (Task 1, probes/mp_probe_mod)
Run: `PROBE_MOD=probes/mp_probe_mod run_probe.sh 150 - -nomovies -connect 127.0.0.1:7808`, no
server listening. Release build (build-vk), MVPS-4.7.3, software GL.
- `ui.PilotSelect.createPilot("MpProbe", true)` -> `true`; `selectPilot("MpProbe", true)`; the
  main hall came up with that pilot (`0.0 state GS_STATE_MAIN_MENU`).
- Posting `GS_EVENT_MULTI_JOIN_GAME` from `GS_STATE_MAIN_MENU` -> `true`, then
  `GS_STATE_MULTI_JOIN_GAME`: the event alone is enough; the main hall button's own extra step
  (`Game_mode = GM_MULTIPLAYER`, mainhallmenu.cpp:380) was not needed to reach the screen.
- With `-connect` the join screen immediately shows the `Joining netgame` popup
  (popup_till_condition with one button, &Cancel; multiui.cpp:1000). A hook that submits every
  popup (probe mod, harness `dismiss_popups`) presses Cancel on it: the engine returned to the
  main hall and then quit. CONSEQUENCE for the bridge: on a client, never auto-submit a popup
  whose text is `Joining netgame`.
- Popups seen on the way: "A new settings file has been created..." (fresh prefs) and the
  "NEW USER TIP" box in the main hall; both dismissable.
- Connection speed: no popup (`os_config_read_string(nullptr, "ConnectionSpeed", "Fast")`,
  multiutil.cpp:2939).
- Movies: `-nomovies` is required for any probe that reads states; the intro movie plays in a
  blocking loop (150 s of screenshots showed the cutscene, no frame hook, no state change).

### 21.2 Standalone + client in one private network (Task 2, probes/mp_match_probe.sh)
Three runs (release build, MVPS-4.7.3): no mission; `-almission M-01` on the client; the same on
the server. Every run: `3. server sockets on :7808 inside the match: 1`, `4. ... REAL network: 0`,
`5. web panel :8080 inside / outside: 1 / 0`.
- Client with `-connect 127.0.0.1:7808 -port 7809` joined over IPv4 inside the namespace: server
  multi.log `Server accepted MpProbe as new client`, `Connect from [::ffff:127.0.0.0]:7809`,
  `Accepted TCP connection from MpProbe`; client multi.log `Starting netgame as Host on
  Standalone server`. No `[::1]` needed. Distinct local ports per process are required and work.
- States on the client: JOIN_GAME -> `GS_STATE_MULTI_START_GAME` (the "start game" screen: game
  name, password, rank limits). It waits for the host's Accept, which only posts
  `GS_EVENT_MULTI_HOST_SETUP` (multiui.cpp:2662); without it the client sat there for the whole
  run. Posting that event from the frame hook moved it on: -> `GS_STATE_MULTI_HOST_SETUP`.
- `-almission M-01` on the CLIENT (the host player; `NETINFO_FLAG_AM_MASTER` here means the
  player who runs create-game, not the standalone): HOST_SETUP -> `GS_STATE_MULTI_MISSION_SYNC`
  -> `GS_STATE_BRIEFING`, with no human. The briefing then waits for commit (the harness's
  `skip_briefing` switch). On the SERVER the flag did nothing: the client stayed in HOST_SETUP.
  **Corrected 2026-12-20/21 (issue #89):** the client with `-almission` did not run the
  standalone's game. The flag sets `Cmdline_start_netgame` (`cmdline.cpp`), which the join screen
  checks before `-connect` (`multiui.cpp`), so the client started a netgame of its own as its
  master and the standalone stayed with no player and no mission; "AM_MASTER" was the client's
  own game. A client with no mission joins the standalone as its host (MULTIPLAYER_HOST); the
  harness now has that client's bridge pick the mission on host setup (section 32).
- Standalone server: `-standalone -port 7808 -nosound -noninteractive`, no display at all
  (`env -u DISPLAY`), reads `multi.cfg` from `<prefs>/data/`; its logs are
  `<prefs>/<mod>/data/multi.log` and `event.log` (release build: no fs2_open.log).
- `Port forward => Failed to init mapping!` in the server log: the engine tried UPnP and could
  not (no route); harmless, and exactly what containment should produce.

### 21.3 Frame hook in multiplayer states (Task 2)
The probe mod's `$On Frame` hook (the same hook the bridge's heartbeat uses) ran in
`GS_STATE_MULTI_JOIN_GAME`, `GS_STATE_MULTI_START_GAME`, `GS_STATE_MULTI_HOST_SETUP`,
`GS_STATE_MULTI_MISSION_SYNC` and `GS_STATE_BRIEFING`: it logged the state change in each and
posted events from START_GAME. One caveat: a state entered and left inside a popup's own loop
(`popup_till_condition`) shows only in the popup's log line, not as a state line.

### 21.4 Found while writing the engine tests (Task 9, 2026-10-12)
- After the briefing, multiplayer returns to the sync screen and waits for the HOST's Launch,
  which is `multi_sync_start_countdown()` (multiui.cpp:7887; non-master hosts send the
  countdown request to the standalone, :8502). Exposed to Lua as `ui.MultiSync.startCountdown()`;
  the bridge calls it on the post-briefing sync only (the same state also appears before the
  briefing). Before this the client sat in `GS_STATE_MULTI_MISSION_SYNC` for 300 s.
- With a warm shader cache and `-nomovies`, a client reaches gameplay in a standalone game in
  about 10 s on software GL; the 351 s of the first engine run was the 300 s timeout above.
- Standalone web panel (TCP 8080, inside the match only): HTTP basic auth with multi.cfg's
  `+webapi_username`/`+webapi_password`, engine defaults `admin`/`admin` (multi_options.h:86);
  the harness kept the defaults until 2026-10-17 (now a random login per standalone, see below).
  `GET /api/1/player` showed the joined player once (at
  ~40 s into a mission) and `[]` for 60 s of polling in two other runs, so the panel is not
  used as test evidence.
  `GET /api/1/netgameInfo` returned `"mission": "", "maxPlayers": 0, "gameState": 1` and
  `GET /api/1/mission` `"time": 0.0` for 30 s while a mission was running with a player in it:
  on Linux these copies (`webapi_netgameInfo`, `webui_missiontime`, stand_gui-unix.cpp:365,
  :790) do not seem to be refreshed in a standalone game. Candidate upstream finding for the
  multiplayer list; not pursued here. `GET /` gives 500 (no `+webui_root`), which was misread
  as "nothing is served": CORRECTED 2026-10-17 (QA SA-1, measured inside a private match). With
  no `+webui_root` the engine passes an EMPTY document root (multi_options.h:89) and mongoose
  builds each file path as root + URL (mongoose.c:1740, defaults only replace NULL options,
  :5101), so `GET /etc/hostname` returned 200 and `GET /etc/` a 40 KB listing with no login;
  `/` fails only because the path becomes "" (`opendir("")`). Basic auth guards only `/api/1/...`
  (stand_gui-unix.cpp:595-628); directory listing is on (mongoose.c:463) and CGI is compiled in.
  Every harness standalone now gets `+webui_root <run folder>/webui`, an empty 0700 folder: then
  `/etc/hostname`, `/etc/`, `/../../etc/hostname` and `/%2e%2e/%2e%2e/etc/hostname` all give 404,
  `/` gives an empty listing, `/api/1/auth` 401 without and 200 with the login. A stock FSO
  standalone on Linux or macOS with no `+webui_root` serves the disk to whoever reaches its port.
  Sent upstream with a fix on 2026-11-17 as pull request 8069 of scp-fs2open/fs2open.github.com.
- The spike script's `kill $SRV` killed a subshell, not the nsenter'd standalone inside it;
  three servers from the spikes kept running for ~30 min inside their dead holders' namespaces
  (containment held: nothing on the real network). Fixed with `exec`; the harness itself stops
  engines through their runner and scope, so this cannot happen to a harness session.
- QA SA-3, confirmed by the head 2026-10-13 00:45 PDT: an ORDINARY single-player harness
  session (no match) binds UDP `*:7808` on every interface of the real machine for its whole
  run (`ss -lunp`: `fs2_open_26_1_0 ... fd=19`; 0 sockets before launch and after stop).
  `game_init` calls `psnet_init` unconditionally (freespace.cpp:2153), so this is every engine
  run, harness v1 included; matches contain match sessions only. Design call for the owner:
  a private network for every session by default, or a documented exposure.

### 21.5 The host role on the engine (QA TA-2, 2026-10-13 00:xx PDT)
- `-startgame -gamename <name> -port 7808 -almission M-01` with a multiplayer pilot: the host's
  multi.log shows `Starting netgame as Host/Server`, `Server performing pre-briefing data sync`,
  `Performing post-briefing data sync` (the bridge's briefing commit and sync Launch), and
  `Entering mission M-01` 8 s after launch. The host role works with no human.
- A client launched after the host connected at the socket level (`Server accepted Alpha as new
  client`, TCP accepted) but stayed in `GS_STATE_MULTI_JOIN_GAME`: the mission was already in
  progress and a plain join cannot enter a running mission; the host deleted the player 19 s
  later. So host-plus-client with `-almission` is an ordering problem: the host must hold in
  host setup until the clients are in, then launch (`--wait-for-players` does, since
  2026-12-21: section 32, "Two players play"); the standalone-plus-clients topology does not have the
  problem because the first client IS the host and picks the mission there (section 21.2's
  correction: not through `-almission`).

## 22. Flight model and gunnery for a Lua pilot (2026-10-15, drill sessions sbf668874, s69b61c5b)
Source lines are from fs2open master at c90188190 (local clone); "measured" means flown on 26.1.0
release, llvmpipe, retail FS2 data, Easy. Drill = `examples/pilot/` (a scripted drone and
1-vs-1 duels in an empty mission).
- **Lasers do not inherit the shooter's velocity.** Non-homing weapons start at their table speed
  along the barrel (weapons.cpp:7401-7414); the parent's velocity is added only under the
  ai_profiles flag `$use additive weapon velocity`, default NO (def_files/ai_profiles.tbl:243;
  applied at weapons.cpp:7446). So a lead solve uses the target's ABSOLUTE velocity. The
  2026-10-12 controller subtracted its own velocity (~30 m of aim error at 500 m) and hit 0/30 on
  the track drill; v2 without its acceleration lead hit 105/396. That v2 also changed the
  steering, gun-mount aim, throttle and fire cone, so the jump is not the velocity fix alone.
- **Guns do not converge.** Bolts fly parallel to the nose from their mounts, so the nose must point
  at (intercept - mount offset). A first learner (12 bolts, projected on the ship's right/up axes
  as first seen, no back-projection, while turning) gave right 0.11 m, up 1.81 m for the Myrmidon
  HL-7. QA (CR-3/SL-3) showed that method is biased ~1 m toward the turn; the learner now
  back-projects each bolt to its firing moment and samples only while hardly turning or sliding.
  The corrected value is in examples/pilot/README.md; it was not compared with the model's
  gun points.
- **Turning.** Desired turn rate = stick x max rate per axis, no speed term (physics.cpp:497-498);
  the actual rate approaches it exponentially with time constant `$Rotdamp`
  (physics.cpp:203-205, formula :108-124); Myrmidon: max rates 1.57 / 1.70 / 1.26 rad/s
  (pitch/yaw/roll), rotdamp 0.35 s (read from `Physics` in Lua). Yaw adds roll:
  desired roll += -heading x max yaw rate x `$Banking Constant` (default 0.5; physics.cpp:532,538).
  Since turn rate does not depend on speed, turn RADIUS = speed / rate: slow down to turn tighter.
- **Speed.** Forward velocity snaps to a ramped goal (no forward damping, physics.cpp:318-321);
  sideways velocity decays with `$Damp`. Engine ETS scales top speed piecewise-linearly: 0.5x at
  zero engine energy, `$Max Velocity` at the default, the overclocked max at full
  (hudets.cpp:220-263). Lua can set `physics.AfterburnerActive`, which bypasses
  `afterburners_start()`'s fuel/cooldown checks (physics_info.cpp:385-391; afterburner.cpp:84-132):
  a pilot script that wants to stay honest must apply those gates itself.
- **Missiles.** Retail Rockeye and Stiletto II are `+Type: HEAT` (weapons.tbl), needing no lock;
  a heat seeker takes the shooter's current target as its homing object at launch
  (weapons.cpp:7013-7019). Hornet, Tornado, Harpoon are ASPECT. Lua cannot read the homing type
  or the HUD lock. Measured (one run each, hits/fired): inside 20 degrees at 200-1200 m, SF
  Dragon duels 2/23 and SM1-01 5/5; tail-only, SM1-01 0/1; loose rule against slower ships,
  SM1-01 7/48; that plus one-in-flight-per-target, SM1-01 5/28. No rule has been measured
  enough to call it best.
- **Countermeasures** are tested against missiles only in the 2 frames after a countermeasure's launch
  (`Cmeasures_homing_check = 2`, weapons.cpp:7358-7360; decremented per frame, object.cpp:1584-1589)
  and only within the countermeasure's effective radius, default 300 m (cmeasure/cmeasure.h:24;
  weapons.cpp:5573, :10103). So a flare dropped while the missile is 450 m out is wasted, and how
  well flares work depends on frame rate.
- **Player hit statistics count hits on invulnerable ships** (scoring_eval_hit at shiphit.cpp:3091
  runs before ship_do_damage's invulnerability return at :2526, called from :3106).
- **A mission restart keeps Lua globals and frame hooks but sends the mission clock back toward
  0**, and object signatures restart (object.cpp:460): stored timestamps then block actions until
  the clock catches up (seen in the drill after a player death, 2026-10-15).
- **The `lua` pre-send check does not see handle fields.** `ba.getCurrentPlayer().Stats.
  MissionPrimaryFriendlyHits` (the real name is `MissionPrimaryFriendlyHit`) passed the check and
  aborted the engine ("Could not find index ... in type 'scoring_stats'", session s69977995).

## 23. Windows: first real sessions (cross-platform Plan B, 2026-11-16, VM, FSO 26.2.0)

Found by launching through `fsoctl` in the Windows 11 VM (software OpenGL, retail data).
Source references are to the 26.2.0 tree.

- **`cf.renameFile` cannot replace an existing file on Windows.** `cf_rename` is the C
  library's `rename()` (cfile.cpp:542-565), which on Windows fails when the target exists. The
  bridge rewrote its heartbeat by renaming a temp file over `ready.json`: the first session
  wrote it once and never again (session sbf9632cb: `ready.json` stayed at frame 1 while
  `ready.json.tmp` kept changing). The bridge now deletes the target and renames again when
  the first rename left the temp file behind; Linux never takes that path.
- **`-no_unfocused_pause` is ignored when in-game options are on, which is the default.**
  `pause_if_unfocused()` (freespace.cpp:4758-4765) returns the option `Game.UnfocusedPause`
  when `Using_in_game_options` is true (mod_table.cpp:1924 sets that default) and reads the
  command-line switch only otherwise. The option is read from `data/<first mod>_settings.ini`
  under the prefs folder (osregistry.cpp:878-972; OptionsManager.cpp:59-65: key
  `Section.Name`, value as JSON). With nothing set, a single-player mission pauses as soon
  as its window is not the foreground one (`game_poll`, freespace.cpp:4772-4788): session
  s7f975c09 logged `GS_EVENT_PAUSE_GAME` one second into the mission and sat in
  `GS_STATE_GAME_PAUSED`. The harness now writes `[Game] UnfocusedPause=false` into that
  file for Windows sessions. Linux sessions were never affected: the window is the only one
  on its Xvfb display and stays in front.
- **The engine closes cleanly on a posted `WM_CLOSE`.** `fsoctl stop` (the runner posts it
  to the engine's window) ended session sbf9632cb with exit code 0.
- **Mesa's software OpenGL shows as `libgallium_wgl.dll`** in the engine's module list
  (launch result of both sessions).
- **A UDP bind on every address makes Windows Firewall add a rule for the program and ask
  the user about it.** The first `fsoctl launch` test-bound the game port as the Linux port
  test does (IPv6 dual stack, `::`). The firewall log (event 2097) shows two block rules for
  `python.exe` added at 22:45:09, one second after session sbf9632cb's folder was created,
  and the question was on the desktop in the screenshot taken afterwards. Repeated with `pythonw.exe`, which had no rule: two rules at
  the second of the bind (23:12:50). The port test on Windows therefore binds nothing and
  reads the socket table (`launcher.port_free`). The engine's own bind gets the same
  treatment once per engine file (the log holds such entries for five engine files); the
  harness adds no firewall rule to prevent it.
- **A fatal Lua API error ends the Windows engine with exit code 0xE06D7363 and leaves a
  minidump beside the executable.** Under `-noninteractive` the error is thrown as
  `LuaErrorException` (osapi/dialogs.cpp:203-206) and nothing catches it. On Linux that is
  SIGABRT (section 19); on Windows the engine's unhandled-exception filter runs first
  (crashdump.cpp:58-62, installed at freespace.cpp:8212), writes
  `<exe name without .exe>_YYYYMMDD_HHMMSS.mdmp` with a UTC stamp from `GetSystemTime`
  (crashdump.cpp:31-38), logs "CRASH DETECTED!!!", and lets the exception end the process.
  Session s8bc8c2e3: exit code 3765269347, dump of 515,757 bytes, no window, no hang. The
  writer returns without a dump if it cannot create the file (crashdump.cpp:40-42), so an
  engine in a folder it may not write to leaves none.
- **The dump records which process wrote it; cdb needs `.ecxr` and a decimal count.** The
  dump's MiscInfo stream held the engine's pid (9776). `cdb -z <dump> -c "kb 30; q"` showed
  three frames of the dump writer; `.ecxr` first gives the crash's own stack; a bare `30` is
  hex to cdb (38 frames came back), `0n30` is thirty. The Windows SDK's installer puts
  `cdb.exe` under `Windows Kits\10\Debuggers\x64` and does not add it to PATH. Started
  without `-c`, cdb ran an `ntsd.ini` from its working folder; with `-c` it did not (a
  `-c` echo and a `-cf` script were the controls that the output shows such a line).
- **Windows sessions do not get the "new settings file" popup.** A fresh preferences
  folder shows it on Linux (section 0 and the stage tests). The harness writes that file for
  Windows sessions before the engine starts (the pause setting above), so the engine has
  nothing to announce; the first popup there is the new pilot's tip (stage tests in the VM,
  2026-11-17).
- **`netstat -ano -p UDP` lists IPv4 sockets only.** A UDP socket bound to `[::1]:7852` with
  IPV6_V6ONLY set was absent from it and present in `-p UDPv6` and in plain `netstat -ano`.
  The engine's dual-stack game socket shows in both (`0.0.0.0:7808` under `-p UDP`). The
  owner lookup reads the plain listing, so a holder in either family counts.
- **FSO on Windows cannot keep its preferences under a path with a letter outside ASCII.**
  `getPreferencesPath` (`code/osapi/osapi.cpp`) reads `FSO_PREFERENCES_PATH` with `getenv`,
  walks it as UTF-8 and, on Windows only, treats any code point above 127 as unsupported
  ("we currently do not support Unicode paths"): a warning and its portable mode, or an
  error if the bytes are not UTF-8. Probe 12 (2026-11-17): with the run folder under
  "José" the engine never started the bridge and did not close when asked; a space and an
  apostrophe were fine. `launch` refuses such a runtime root (`launcher._check_run_folder`).
- **A file another process has open cannot be renamed over on Windows, and a read can fail
  while it is being replaced** (probe 11, 2026-11-17: 31 to 33% of renames and about 10% of
  reads under two looping readers; none on Linux). Session records are written and read
  with a bounded retry there (`session._while_busy`, `_read_record`).
- **An exclusive create on Windows follows a link whose target does not exist** and creates
  the target (measured 2026-11-17 through `win_safefs.write_atomic`; a link to an existing
  file is refused). The Windows file guard therefore uses a random temp name.
- **`EnumWindows` returns zero with error code 0** on a listing that worked, while a desktop
  is polled for a window still being made. **An ended process can still be opened for a
  moment and still gives its start time. Asking about a process id nobody has fails with
  error 87.** All three decide how `win_desktop` and `win_procs` read a failed call.
- **A job's name is known only inside the Windows login that made it** (2026-11-17: from an
  ssh login a live desktop session's job was "not found"; its runner's process id and start
  time could be read). The launcher asks about the recorded runner before it calls a
  session gone (`launcher._gone`).
- **The `lua` pre-check works on Windows once `api_docs` has run for the build**: the call
  that ended the engine in the first crash test (`ba.noSuchFunctionAtAll()`) was refused
  before sending on 2026-11-17. The bracket form the refusal names still reaches the engine.

## 24. Weston display (2026-11-18 probe, 2026-11-20 implementation; RTX 5080, NVIDIA 615.78.08)
- Working shape: `weston --backend=headless --renderer=gl --socket=<name> --width W
  --height H --idle-time=0` (default shell) with `Xwayland -fullscreen -geometry WxH -displayfd`
  inside it. Game, screenshots (`import`), and xdotool XTEST input behave as under Xvfb.
- Kiosk shell + full-screen Xwayland: Weston crashed (kiosk-shell.so,
  `kiosk_shell_output_set_active_surface_tree`, two core dumps). Weston's own rootless X layer:
  the game window shrank to 1242x629, whole-screen grabs failed, XTEST keys never arrived.
- Frame rate, retail SM1-01, Release build of master: 60 fps (911 frames in 15 s, mean 16.7 ms,
  p99 17.2 ms) on Weston; the probe measured 15-52 fps on Xvfb.
- NVIDIA's OpenGL maps `libGLX_nvidia.so` and `libnvidia-glcore.so`, not `libnvidia-glvkspirv.so`;
  a Vulkan run on NVIDIA maps `libGLX_nvidia.so` as well, so the library check reads Vulkan first.
  `glxinfo -B` on the session's display gives the renderer string (GPU name vs `llvmpipe`).
- Video memory per Weston session, retail SM1-01: about 314 MiB (1, 2, 3 sessions: +314, +627,
  +941 MiB; all returned at stop).
- Engine tier 68 of 69, qtFRED tier 7 of 7, Vulkan tier 1 of 1 with Weston the default; the one
  failure (the sandbox seeing /home) fails the same way on main.

## 25. -mod parts that name a subfolder (2026-12-08, session scd8c2883, 26.3.0 debug build)

- Source: `cf_add_mod_roots` (code/cfile/cfilesystem.cpp) joins the root folder, a separator and
  each comma-separated -mod part as written, then turns `/` and `\` into the system's separator.
  It does so for the user (prefs) folder first and then for the working folder.
- Measured on Linux with a Knossos library as FS2PATH: `-mod
  fso_harness_bridge,SCPUI-1.1.4/content,...` loaded files from the package subfolder
  (`cf.fileExists("undo-o.png", "data/interface", false)` true; a missing name false).
- An engine build in a Knossos library (`bin/<id>-<version>/`, mod.json `"type": "engine"`)
  holds executables and no `data/`: it is a binary (FSO_BIN), not a mod.
- Measured on Windows 11 (the test VM, 26.2.0 debug build, 2026-12-09): `--mods
  fsohpkg-1.0.0/fsohpkg` with a file at `FS2\fsohpkg-1.0.0\fsohpkg\data\interface\fsoh_probe.png`;
  `cf.fileExists("fsoh_probe.png", "data/interface", false)` true, a missing name false.

## 26. Windows legacy config mode ignores FSO_PREFERENCES_PATH (2026-12-08, from source)

Reported from a contributor's Windows machine (FSO 26.3.0 nightlies 20261206/20261207, game
folder `C:\FreeSpace\FS2`). Six launches, hidden and `--visible`, with mods and with none:
none became ready. The run folder's `engine.log` and `runner.log` were empty, and the session's
prefs held only what the harness wrote. The same engine started by hand worked. Source
references are to FSO master 83868f2 (2026-12-07).

- **The engine picks legacy mode from the registry and the prefs folder.**
  `os_is_legacy_mode` (`code/osapi/osapi.cpp`): the old config is a `Software\Volition\FreeSpace2`
  key (`key_mod_time`, `code/osapi/osregistry.cpp`: HKLM in the 64-bit view, or the user's
  `VirtualStore\MACHINE\SOFTWARE\WOW6432Node\...` copy; any open error other than "not found"
  counts as the key being there). The new config is `<prefs>\fs2_open.ini`. Old only means
  legacy. Both present means the newer one wins, compared in whole seconds with ties going to
  the new one. Neither present means not legacy.
- **Legacy mode on Windows uses the working folder for everything.** `os_get_config_path`
  returns `.\<subpath>`, `cf_build_root_list` adds no user root, and `profile_read` reads no
  config file. A bridge's `cf.openFile(..., "data/cache")` then resolves to
  `<FS2PATH>\fso_harness_bridge\data\cache`. It never saw the session's `switches.txt`, and its
  heartbeat went where the launch never looks.
- **The legacy-mode notice is lost when the engine is killed.** The engine prints "FSO is
  running in legacy config mode..." to stdout. Redirected to a file, stdout is buffered, and the
  runner's kill discards the buffer. A release build writes no `fs2_open.log` either. Nothing
  in the run folder said why.
- **Why the VM never showed it (section 23):** retail data was copied into the VM, so there was
  no installer and no Volition key. Linux sessions are not affected: the legacy location there
  is `~/.fs2_open`, and each session has its own HOME.
- **Fix:** Windows sessions get an empty `prefs\fs2_open.ini` just before the engine starts
  (`launcher._keep_out_of_legacy_mode`). An empty file is ASCII with no sections
  (`guess_encoding`, `profile_read`). Remaining hole: a legacy-mode engine that writes the key
  after the file is made, within the same launch, wins again. Not yet run on the contributor's
  machine.
- **Measured in the Windows test VM (2026-12-09, 26.2.0 debug build, SM1-01).** The only change
  to the VM was the per-user key
  `HKCU\Software\Classes\VirtualStore\MACHINE\SOFTWARE\WOW6432Node\Volition\FreeSpace2` (a
  64-bit engine reads the WOW6432Node copy, `needsWOW64`). The harness before the fix (cb5d015)
  got no heartbeat in 120 s; the engine wrote `ready.json` to
  `C:\FS2\fso_harness_bridge\data\cache`, and the run folder's `engine.log` and `runner.log`
  were empty, as on the contributor's machine. With the fix (7f76c81) the same VM launched,
  reached gameplay, ran 10 mission seconds, answered Lua and a sexp, took a screenshot and
  stopped, and the session's `fs2_open.log` read "Legacy config mode is DISABLED. Reason:
  Legacy mode disabled since the new config location was used more recently than the old
  location."

## 27. Event and goal status around a mission's end (2026-12-06, a 26.3 build; the log names none)

Measured with a scratch SM1-01 whose three added events (repeat count 1) are `( when ( >
( mission-time-msecs ) 20300 ) ( do-nothing ) )` ("HEnd Late"), the same at 20500 with
`( end-mission )` ("HEnd Now", true in the evaluation that ends the mission) and one that never
fires ("HEnd Never"). Each was read with the bridge's own `is-event-true-delay` /
`is-event-false-delay ... 0` at four moments:

| Moment | In mission | HEnd Now | HEnd Never | Goal |
|---|---|---|---|---|
| On Mission About To End | yes | pending | pending | incomplete |
| On Mission End | yes | pending | pending | incomplete |
| On State End, GAME_PLAY to DEBRIEF | no | true | pending | incomplete |
| the debriefing's first frame | no | true | false | failed |

- Asked with the `-delay` operators (`sexp_event_delay_status`, `code/parse/sexp.cpp`), an event
  that fires on the current frame reads "not yet" while the mission is on ("at least one frame
  must elapse first"), so at About To End the ending event reads pending; `is-event-incomplete`
  already reads it as done there, and plain `is-event-true` (`sexp_event_status`) has no such
  check. The same `-delay` code skips the check when the
  game is not in a mission ("allows debriefings to check events that have fired on the same
  timestamp that the mission ends"), so once the mission is stopped it reads true.
- `game_leave_state` stops the mission (`freespace_stop_mission`, `freespace2/freespace.cpp`)
  before it runs On State End, and only then does the debriefing's entry fail every incomplete
  goal and mark every event not yet done false (`mission_goal_fail_incomplete`,
  `code/mission/missiongoals.cpp`).
- So On State End is the one moment the bridge's `-delay` reads (`H.event_status`) give the
  run's own last statuses. The bridge's final look (`H.final_look`) is taken there.

## 28. The screens before a mission, and what their own buttons post (2026-12-16, issue #60)

Measured on a 26.3 build (tests/test_fiction_engine.py, scratch copies of SM1-01) and read from
source (`freespace2/freespace.cpp` GS_EVENT_START_GAME, `missionui/fictionviewer.cpp`,
`missionui/missioncmdbrief.cpp`, `missionui/redalert.cpp`):
- After loading, a single-player mission shows the fiction viewer when it has a stage whose
  `$Formula` is true, else the command briefing, else the red alert screen, else the briefing.
  Multiplayer clients take the same route (`network/multimsgs.cpp`).
- The fiction viewer's Accept (`fiction_viewer_exit`) posts GS_EVENT_CMD_BRIEF when the mission
  has a command briefing, else GS_EVENT_RED_ALERT for a red-alert mission, else
  GS_EVENT_START_BRIEFING. The command briefing's exit (`cmd_brief_exit`) posts GS_EVENT_RED_ALERT
  for a red-alert mission, else GS_EVENT_START_BRIEFING. The red alert screen's Continue posts
  GS_EVENT_ENTER_GAME in single player (`multi_ts_commit_pressed` in multiplayer).
- Lua sees the two facts the choice needs as `mn.hasCommandBriefing()` (FSO PR #4584, 2022-08)
  and `mn.isRedAlertMission()` (fs2open 8e108f7745, 2020-08); `ui.FictionViewer` has no accept
  function. `ui.Briefing.commitToMission` (PR #4656, 2022-09) is newer than both. Reading a name
  a library lacks (`mn.x` on an older build) is a fatal "Could not find index" (`scripting/ade.cpp`).
- A mission with no command briefing passes straight through that state: `cmd_brief_init`
  returns early with no stages and `cmd_brief_do_frame` calls `cmd_brief_exit`
  (missioncmdbrief.cpp).
- `+Red Alert:` in the mission info sets the red-alert flag after `+Flags:` is read
  (`missionparse.cpp` parse_mission_info): a test mission becomes red-alert by that line, not by a
  bit in `+Flags`. A red-alert mission started with `-start_mission` (no campaign) still shows the
  red alert screen, and GS_EVENT_ENTER_GAME from it starts the mission.
- A fiction viewer's text file is read from the mod's `data/fiction` folder (`$File:` names it).
- (2026-12-18, issue #63) Lua library names can be tested without the fatal lookup: an engine
  library's functions and sublibraries sit in the raw table `getmetatable(lib).__ademembers`
  (scripting/ade.cpp), so `rawget` on it answers present/absent. Probed on a 26.1 build:
  `ui.MultiSync`, `ui.MultiSync.startCountdown`, `ba.postGameEvent`, `engine.addHook` present, a
  made-up name absent. Virtual variables (`ba.MultiplayerMode`) are not in it.
- (issue #63, from the engine's history) `ui.Briefing.commitToMission` arrived 2022-09-22
  (5f183832e1) calling `commit_pressed()` and returning nothing ("WIP, do not use!"); by
  release_23_0_0 it returned `commit_pressed(true)`'s number (0 = success);
  `ui.MultiSync.startCountdown` 2024-04-02 (052b4b29e9, PR #6077); the multiplayer branch
  (`multi_ts_commit_pressed()`) and the `COMMIT_*` results 2024-04-17 (002783ce7c, PR #6090).
  The red alert screen's Continue calls `multi_ts_commit_pressed()` in multiplayer
  (redalert.cpp); a commit there lands on the post-briefing sync (missionshipchoice.cpp). A
  standalone never shows the red alert screen (it waits in GS_STATE_MULTI_STD_WAIT, multiui.cpp).
  Launch is the host's, and `ba.getCurrentMPStatus()` says which this session is:
  MULTIPLAYER_MASTER / HOST / CLIENT (base.cpp). A red-alert copy of M-01 hosted with every skip
  reached gameplay once the red alert screen counted as the briefing for Launch.

## 29. The engine's first mouse move (2026-12-16, issue #62)

Measured with a scratch mod counting the `On Mouse Moved` hook from Game Init and snapshotting the
count at `On Gameplay Start` (tests/test_prime_pointer_engine.py), SM1-01 with every skip:
- Without the harness's move: 0 hook calls by gameplay, on Linux (26.3, Weston and Xvfb) and on
  Windows (VM, 26.2.0, the session's own desktop). A player's game normally gets moves from the
  real mouse.
- Mods that keep the pointer only from that hook then hold nil: axui.lua (tss, Solaris, tvwp and
  other mods) sets MouseX/MouseY only in its hook (axui.lua:9, 1273) and compares them at a click
  (proBox `$On Mouse Released` -> `AXUI:IsMouseOver`, axui.lua:1297), which ends the session.
- The hook runs only for a non-zero delta (`io/mouse.cpp` mouse_event); the delta is SDL's, and
  SDL clears its last position on a new mouse focus, so the first motion after the pointer enters
  carries none (SDL 3.4 `SDL_mouse.c`). `io.forceMousePosition` moves nothing unless the window is
  in front (`mouse_force_pos`, `os_foreground`).
- With the move (xinput.prime_pointer, right after the bridge's first frame): Linux, a warp into
  the window then 2 px: 1+ calls, all before On Gameplay Start (both displays). Windows, two posted
  WM_MOUSEMOVE: 1 call, before On Gameplay Start, at (cx + 2, cy), the second post; no other
  call before gameplay.
- Issue #61's probe on a hidden Windows desktop (single posted moves, the position read with
  io.getMouseX a second later and inside an On Mouse Moved hook): every reading was the window
  centre (640,360), not the posted point; a posted WM_LBUTTONDOWN reached the engine; posted keys
  did not (SetForegroundWindow returned false, even after AttachThreadInput), and SendInput from
  that desktop returned 0 with error 5.

## 30. Campaigns from the main hall, the handoff screens and the loadout pools (2026-12-18, issue #68)

Measured on a 26.1 build with the stock FreeSpace 2 campaign (tests/test_campaign_engine.py) and
read from source (`scripting/api/objs/player.cpp` loadCampaign, `freespace2/freespace.cpp`
GS_EVENT_NEW_CAMPAIGN, `missionui/missionscreencommon.cpp`, `scripting/api/libs/ui.cpp`,
`missionui/missiondebrief.cpp`):
- `player:loadCampaign(name)` (fs2open e9b2047769, 2021-03) stores the name on the pilot, loads the
  campaign with the pilot's save, and posts GS_EVENT_MAIN_MENU; it returns true for any valid
  player, whether or not the file loaded. GS_EVENT_NEW_CAMPAIGN (the ready room's Continue) then
  starts the campaign's current mission; when the campaign cannot be loaded it does nothing and the
  game stays at the main hall. A new pilot's Training-1 started this way with every skip.
- The campaign file is saved as each mission starts (the pilot's `NAME.<campaign>.csg` changed as
  SM1-01 began), so a second session given the first one's `data/players` and the same campaign
  starts at the mission the first had reached.
- `ui.ShipWepSelect.Ship_Pool` / `Weapon_Pool` (FSO PR #4698, 2022-09) read through `Ss_pool` /
  `Wl_pool`, which `common_select_init` sets when a briefing opens and `common_select_close` clears
  (through `common_reset_team_pointers`); the indexers dereference them unchecked, so a read outside a briefing ends the game. Read
  on the briefing's second frame they held what the default loadout left: SM1-01's `+Weaponry Pool`
  lists Subach HL-7 4, Akheton SDG 4, Rockeye 35, Tempest 970, and the pool read Akheton SDG 4,
  Rockeye 15, Tempest 650. A class the mission does not offer reads -1 (ships) or 0 (weapons).
- `ca.getNextMissionFilename()` names the mission being played until the debriefing opens
  (`debrief_init` calls `mission_campaign_eval_next_mission`); there it names where Accept goes.
  Training-1 ended at once (goals failed) named Training-1 again. Names from `ca` keep ".fs2";
  `mn.getMissionFilename()` does not.
- The stock debriefing's Accept is Ctrl+Enter (`set_hotkey(KEY_CTRLED+KEY_ENTER)`); a failed mission
  raises "You have failed this mission and cannot accept" (Return to Debriefing / Go to Flight Deck
  / Replay Mission). Both the hotkey and a click raised it. `ui.Debriefing.acceptMission` calls
  `debrief_close` itself and is meant for scripted debriefings.
- `ca.jumpToMission(file, false, true)` from the main hall marks earlier missions skipped, keeps the
  campaign's loadout and posts GS_EVENT_START_GAME; SM1-01's briefing then reported previous
  Training-3.
- (QA round, same day) The red alert screen and the debriefing are set up when their state is
  entered (`game_enter_state`: `common_select_init` and `red_alert_init`, `debrief_init`), and a
  skip or a mission flagged for no debriefing can leave them on their first frame, so a record
  taken there must be taken on that frame. The red alert screen has live pools too.
  `GS_STATE_BRIEFING` is re-entered from team, ship and weapon select, options and gameplay help,
  and `GS_STATE_DEBRIEF` from medals and options, without a new handoff (the engine's own lists in
  `game_enter_state`). A won copy of SM1-01 (goal formula `( true )`) in a three-mission scratch
  campaign handed off through `keys ctrl+Return`; `allow-weapon "Prometheus S"` in the first
  mission showed in the second briefing's `AllowedInCampaign` classes (FSO 2023-08); the third, a
  red-alert mission, was recorded with every skip on. A campaign file without `#End` ends the
  engine at startup ("Required token = [#End] or [$Mission:]", parselo.cpp).
- Lua library names can be tested without the fatal lookup: an engine library's functions and
  sublibraries sit in the raw table `getmetatable(lib).__ademembers` (scripting/ade.cpp), so
  `rawget` on it answers present/absent (probed on a 26.1 build: `ui.MultiSync`,
  `ui.MultiSync.startCountdown`, `ba.postGameEvent`, `engine.addHook` present, a made-up name
  absent). Virtual variables (`ba.MultiplayerMode`) are not in it, and a class handle's fields
  (`AllowedInCampaign`) are not library names.
- With SCPUI loaded (MVPS 5.0.3 + SCPUI 1.1.4, 26.1 build, 2026-12-18) the briefing record's pool
  read did not crash, but SM1-01's pools read 0 of every class for seconds into the briefing:
  SCPUI's briefing sets the pointer up (ui.Briefing.initBriefing) and fills the pools in its own
  loadout screen. The bridge leaves the pools out of the record when SCPUI is loaded. The fiction
  viewer and the command briefing also set the pools up (common_select_init in game_enter_state).
- A mission flagged for no debriefing accepts inside `debrief_do_frame` before `gr_flip`
  (missiondebrief.cpp), and the bridge runs from On Frame (called by `gr_flip`), so it never
  sees that debriefing. `ui.LoopBrief.setLoopChoice` sets the loop fields and closes the mission
  (mission_campaign_mission_over) but posts no event; leaving the stock loop screen runs
  loop_brief_close, which closes it again, so on the stock screen it must not be used. SCPUI's
  loop screen posts GS_EVENT_START_GAME after it, and its On State End override skips
  loop_brief_close. A pre-debriefing cutscene flips frames while GS_STATE_DEBRIEF is current and
  before debrief_init (movie.cpp, freespace.cpp game_enter_state): with movies on, the debriefing
  record's `next` can still name the mission flown (read from source, not run).

## 31. Telling a pre-2023-08 engine from the binary (2026-12-19, issue #74)

`--campaign`'s briefing records read each class's `AllowedInCampaign` (2023-08), so the launch
looks for that name in the engine binary the way it looks for hook names (`features.scan_bytes`:
a NUL-delimited string). Measured with `features._scan_file` on three builds (two Linux, one Windows
`.exe` scanned on Linux):

- fs2_open 26.1.0 (AVX2): scanned, `AllowedInCampaign` present, 8 of the hook names, `-seed`.
- fs2_open 3.8.1 (from the Wings of Dawn EX17 AppImage, its squashfs unpacked with `unsquashfs
  -o 187976`): scanned (5 of the hook names found), `AllowedInCampaign` absent, no flags. So the
  old build reads as "scanned without the name" and `--campaign` is refused, not let through.
- fs2_open 26.2.0 x64 SSE2 for Windows, release and FASTDBG `.exe` (the official release zip,
  scanned on Linux, never run): scanned, `AllowedInCampaign` present, 9 of the hook names, `-seed`.

The packed AppImage itself is not readable (the engine sits in compressed squashfs), so a launch
of the packed file is let through; so is a wrapper script.

**A name the scan cannot find (2026-12-21).** Release builds made with GCC on Fedora 45 (26.1.0,
and FSO master of 2026-12-20) do not hold "On Message Received" as one string: `strings` shows
its first 16 bytes ("On Message Recei") and no more, because the optimizer builds the
19-character name inline. A debug build of the same source has the whole NUL-delimited string.
`features._scan_file` finds 8 and 9 of the ten hook names on the two release builds and all ten
on the debug build, so the "8 of the hook names" above was one short, and no `message` record
was written on those builds. The engine's own list of its hooks is in the reference `api_docs`
writes (`scripting.json`, "actions": 94 names for the 26.1 build): the dump and `addHook` read
one registry (`scripting.cpp`: OutputDocumentation and scripting_string_to_action both walk
`scripting::getHooks()`). Any mod list's reference serves: every hook is a constant of the
engine's own code that adds itself to that registry when it is constructed, before main()
(`hook_api.cpp`, HookBase's constructor), so no table can add or remove one. (The dump itself
is written in `script_init`, after the ship and weapon tables and before the scripting
tables: `freespace.cpp`, `scripting.cpp`.) A launch now completes the scan's list from a cached reference of the
build (`docs.reference_hooks`), only for a file the scan read as an engine; the bridge says
"not found in this build's file" for a scanned list and "not in this build" for the engine's
own. The bridge cannot try a name instead: `engine.addHook` with a name the build lacks is a
LuaError (`scripting/api/libs/engine.cpp`), which ends a `-noninteractive` session. The same
call refuses a deprecated hook when its deprecation is at error level, or at warning level and
the mod targets the deprecating version or later (a warning otherwise), and the dump carries
no deprecation data: a gap the scan shares. Two hooks are deprecated today, since 23.2, both
at warning level for a plain `addHook` (On Splash Screen, whose override is at error level,
and On Death; `global_hooks.cpp`); the bridge uses neither.
Flags and Lua API names are not exposed to this: the engine keeps a pointer to each
(`cmdline_parm`'s `const char *name`, `ade.h`), so the literal is in the file whole.

Run on the 2026-12-20 release build, retail SM1-01, twice in a row (one build, Linux: two
cells of what the change promises; a script, a packed AppImage, a debug build and Windows were
not run). With no reference cached:
the list came from the scan, 9 hooks were handed to the bridge, it said "not found in this
build's file" for On Message Received, and 4 s after the first frames the log held 2 `hud`
records and no `message` record. Then `api_docs` for the build and MediaVPs 4.7.3 (53 s). The
next launch took the list from the reference: 10 hooks, On Message Received "installed", and
the log held the mission's first message ("Convoy Visual", from Alpha 2) beside the same 2 `hud`
records.

## 32. Which machine is told of ship damage in multiplayer (2026-12-21, issue #83)

The engine applies ship damage, and so runs On Ship Damage, only in single player and on the
machine that runs a multiplayer game: the hook's own description (`global_hooks.cpp`), and
`ship_do_damage` ("multiplayer clients don't do damage", `shiphit.cpp`), where the hook reports
what the ship lost and returns early when that is nothing. `ba.getCurrentMPStatus()` asks
MULTIPLAYER_MASTER first (`scripting/api/libs/base.cpp`), so a player host and a standalone
server both read MASTER, and it never answers MULTIPLAYER_STANDALONE.

Measured on a 26.3 release build (FSO master of 2026-12-20, MediaVPs 4.7.3, retail M-01, private
matches):

- **A player host alone** (`role host`, `--mission M-01`): the run's `mission` record says `mp`
  MULTIPLAYER_MASTER; `wait_for damage any` was met after 15.6 s by a real hit; the ledger is fed.
- **A true client**: a standalone server, and one client launched with no mission, which the
  server makes the game's host ("Starting netgame as Host on Standalone server" in its
  multi.log). Its `mp` is MULTIPLAYER_HOST, on the host setup screen and in the mission. In 50 s
  of the mission its own ship went to 0 of 275 hull and three ships died, and the client wrote
  3 `arrive`, 3 `death`, 5 `hud`, 1 `event`, 1 `collision` and no `damage` record: the kill and
  arrival hooks run on a client, the damage hook does not. The standalone's log names the
  mission ("Entering mission M-01.fs2").
- **How that client got into a mission** (by hand, before the harness did it: until
  2026-12-21 a client given a mission started its own game, issue #89, and a player host started
  before anyone could join, issue #90). From the `lua` verb on the host
  setup screen: `ui.MultiGeneral.getNetGame():setMission(nm)` with `nm` the entry of
  `ui.MultiHostSetup.NetMissions` whose `Filename` is the mission (84 entries here), then
  `ui.MultiHostSetup.closeMultiHostSetup(true)` in a LATER command. In the same command the
  close did nothing: on a host that is not the master the pick goes to the server and comes
  back before `Netgame.mission_name` holds it, and the close looks the mission up by that name
  (`ui.cpp` closeMultiHostSetup; `multi_create_list_set_item`). Three seconds later it went to
  GS_STATE_MULTI_MISSION_SYNC at once. There the bridge leaves Launch alone for a session with
  no mission of its own; `ui.MultiSync.startCountdown()` from `lua` started the game.

- **A damage wait sent before the mission, on that client** (from the host setup screen, 400 s
  timeout): taken, and refused 72 s later, when the mission began, with the reason and exit 7;
  the bridge's error count stayed 0. The same wait sent in the mission is refused at once. The
  ledger said `available: false` with the reason; `checks` on damage were inconclusive live
  and after the stop, while `forbid death` of a ship that is not there passed.

- **The standalone's own log** (the standalone sessions of the client runs above, read after
  they stopped; three of them had run the mission): each holds a `mission` record (M-01, `mp`
  MULTIPLAYER_MASTER), then `arrive`, `hud`, `death`, `damage` (62, 76 and 68 records) and
  `mission_end`. None holds a `goal` (this was before the goal hook: "Goals in a
  standalone's log" below), `event` or `final_look` record, and no standalone wrote
  `ready.json`: no bridge frame runs there, so no command is answered while it lives.
  `events` read a log from the files once its session had stopped (tried on one); `checks`
  refuses a standalone's session. A fourth standalone, which ran no mission, left no event
  log at all. So in a game a standalone runs the damage is recorded, by the one session that
  cannot be asked while it runs. This corrects "a standalone records nothing" (issue #89):
  that was measured on a standalone that never ran a mission.

- **The harness's standalone topology, fixed (issue #89, 2026-12-21).** With the client given
  `--mission` the harness passed `-almission`, which made the client start a game of its own;
  without it the client joins, the standalone makes it the game's host (MULTIPLAYER_HOST), and
  it lands on host setup. Three things the bridge then has to wait for, each from the engine's
  own code and each seen on the 2026-12-20 build: (1) such a host's mission list comes from the
  server (`send_mission_list_request`, multiui.cpp), and read empty on host setup's first
  frame; (2) the commit looks the mission up by the netgame's name, which arrives in the
  server's reply to the pick; (3) the standalone drops the host's Launch press unless it is on
  its own sync screen (`process_countdown_packet`, multimsgs.cpp), and the host's press is
  latched: pressed one frame after a red alert's commit, four runs in five sat on the sync
  screen for good. The bridge now presses when every player Lua lists is "Ready To Enter
  Mission" (the real Launch button's condition); the host turns ready only on the standalone's
  player-settings packet, which the standalone sends from that screen. Three runs in three
  then reached gameplay, as did M-01 with the standalone's multi.log saying "Entering mission".
- **Two clients (2026-12-21, the 2026-12-20 build, retail M-01).** The mission list did arrive
  in pieces: the carrier's bridge saw 81 missions, picked, then saw 84 and picked again (a later
  packet had re-selected item 0). A second client launched 1 s after the carrier joined before
  the commit, and both reached the briefing, where `commitToMission` answered
  COMMIT_MULTI_PLAYERS_NO_SHIPS on both, so that game did not reach gameplay (why, and what
  changed: "Two players play" below). A second client launched 4 s later arrived after the
  commit and stayed on the join screen: a game between forming and its mission takes no one
  (`multi_eval_join_request`, JOIN_DENY_JR_STATE, multiutil.cpp).
- **Goals in a standalone's log (2026-12-21, FSO PR #6534's hook, 2025-01-18).** On Mission Goal
  Status Changed runs on a standalone: with M-01's first goal changed to `( has-time-elapsed
  3 )` and its second to `( false )`, the standalone's log held one `goal` record for each
  (complete, failed) and the client's log the same two, from its once-a-second look. The engine
  evaluates goals on every simulated frame and runs the hook from `mission_goal_status_change`
  (missiongoals.cpp), before it stores the status. Goals still open when a mission is over, or
  at a campaign's red-alert handover (redalert.cpp), are failed by
  `mission_goal_fail_incomplete`, which writes the status directly and runs no hook. A traitor's
  `mission_goal_fail_all` is single-player only. Both GCC release builds hold the hook's name as
  one string, so the scan finds it.

- **Two players play (2026-12-21, issues #90 and #108, the 2026-12-20 build and FSO 26.1, retail
  M-01).** The engine gives every player a ship before the briefing (`multi_ts_assign_players_all`).
  With more than one player it refuses each commit until this player's team is locked
  (`multi_ts_commit_pressed`, multiteamselect.cpp: COMMIT_MULTI_PLAYERS_NO_SHIPS, after a popup;
  a red alert is exempt). The game's host locks, in team-versus-team each team's captain:
  `ui.MultiGeneral.getNetGame().Locked = true` is that button (`multi_ts_lock_pressed`, no effect
  from anyone else), and the others read `Locked` true once the packet arrives. The flag is
  cleared at each mission's load (`multi_ts_common_level_init`, called from freespace.cpp). A
  player host started with `-startgame` and no `-almission` lands on host setup and stays there,
  as MULTIPLAYER_MASTER, so the bridge can wait for players and pick the mission there, as it
  does for a standalone's host. Three players on a player host, two on a standalone and two in
  a red alert all played.
- **An early Lock crashes a slow player (2026-12-21, the 2026-12-20 build).** On the lock packet a
  client runs `multi_ts_sync_interface`, which reads `*Ss_pool` whatever screen it is on, and
  that pointer is null until the first briefing-type screen (`common_select_init`). "Go to the
  briefing" only queues an event, so a client that reads both packets in one frame dies there.
  Reproduced with a client stalled 3 s a frame on the sync screen, while the host locked on its
  fifth briefing frame: SIGSEGV in `multi_ts_sync_interface` from `process_pslot_update_packet`.
  The bridge therefore presses Lock only once every listed player's `State` is one of the
  briefing screens (or "Waiting", after a commit). A person is slower than the race, but the
  engine does not guard it.

- **Goals in a standalone's log (2026-12-21, FSO PR #6534's hook, 2025-01-18).** On Mission Goal
  Status Changed runs on a standalone: with M-01's first goal changed to `( has-time-elapsed
  3 )` and its second to `( false )`, the standalone's log held one `goal` record for each
  (complete, failed) and the client's log the same two, from its once-a-second look. The engine
  evaluates goals on every simulated frame and runs the hook from `mission_goal_status_change`
  (missiongoals.cpp), before it stores the status. Goals still open when a mission is over, or
  at a campaign's red-alert handover (redalert.cpp), are failed by
  `mission_goal_fail_incomplete`, which writes the status directly and runs no hook. A traitor's
  `mission_goal_fail_all` is single-player only. Both GCC release builds hold the hook's name as
  one string, so the scan finds it.

From the source, not run:
- **Messages by machine.** A builtin message is queued on a machine only when it is for everyone
  or for that machine's player, and the master sends on only four builtin kinds
  (`missionmessage.cpp` message_send_builtin; `multi_message_should_broadcast` in
  `multiutil.cpp`: ARRIVE_ENEMY, HELP, BACKUP, SUPPORT_KILLED) and what is aimed at one player,
  to that player. A message the mission sends is queued and sent to everyone, unless it is
  given a team in a team-versus-team game: `message_filter_multi` drops it on the machines of
  another team, sender and receiver alike. So in a multiplayer game no machine's log holds
  every builtin message, and in a team game not every mission message either.
- **Departures on a client.** For a warp-out the packet only starts the client's own effect
  (`multimsgs.cpp` process_ship_depart_packet, `shipfx_warpout_start`), and On Ship Depart runs
  when that effect ends (`ship_cleanup`); the start returns early when the client's copy of the
  ship is dying or disabled. A bay departure and a vanish come as a packet that calls
  `ship_actually_depart`. A destroyed subsystem comes as a packet that calls the function with
  the hook in it.

Not measured: `depart` and `subsystem` records on a client (none happened in the window), and
whether a client's goal and event records are complete. `checks` decides on both kinds as it
does in single player; the guide says they were not measured.

**A mission that really ends** (26.1 and the 2026-12-20 build, single player, `( end-mission )`
run as a sexp two seconds in): the log holds `mission_end` and then the bridge's `final_look`
record, and a `forbid` on a goal that is not there is then "passed: not seen"
(tests/test_observe_engine.py).

One more thing the same runs showed: both release builds (26.1 and 26.3) report On Message
Received as "not in this build" although the source has it. The name is not in those binaries
as one string (`strings` shows only its first 16 bytes, "On Message Recei": the optimizer
builds the 19-character name inline), so the scan in section 31 misses it and no `message`
record is written there. A debug build of the same source has the whole string.
