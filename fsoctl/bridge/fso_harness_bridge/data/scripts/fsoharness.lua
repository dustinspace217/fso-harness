-- FSO harness bridge: runs inside the engine, polls numbered command files in its cache folder,
-- runs each command and writes a numbered reply. Loaded by fsoharness-sct.tbm via require().
--
-- Rules this file keeps (each learned on the real engine, docs/research/2026-10-12-probe-results.md):
--   * File access only through the engine's cf API, never io.* (research note on io.lines/io.input).
--   * Never open a file in append mode: the debug build asserts on cf append to an existing file.
--   * All per-frame work runs inside pcall: a Lua error escaping a hook opens a blocking error box
--     (or aborts under -noninteractive), which would hang or kill the session being tested.
--   * Popups are answered by Submit AND an override on that frame (take_popup_override), because
--     the engine discards a bare Submit and re-shows some popups forever.
--   * Never call error(): the engine's built-in forwarders.lua replaces the global error (and
--     print) with ba.error, which is a fatal engine Error() even inside pcall. Refusals go through
--     H.raise (assert, which is not replaced). Never read a field that does not exist on a handle:
--     engine-raised Lua errors cannot be caught by pcall under -noninteractive and end the engine.
--   * Startup files the harness leaves here are never *.json or *.bin: with a mod loaded, the
--     OpenGL renderer deletes those extensions from mod cache folders while it starts
--     (gropenglshader.cpp opengl_purge_shader_cache_type), before On Game Init runs. Command and
--     reply files are *.json but only exist after the first heartbeat, i.e. after that purge.
local json = require("dkjson")

local H = {}
H.VERSION = "unknown"          -- replaced at init from fsoharness-version.txt (see read_version)
H.DIR = "data/cache"           -- resolves to <prefs>/<first mod>/data/cache for writes
H.HEARTBEAT_EVERY = 30         -- at most this many frames between ready.json writes
H.HEARTBEAT_SEC = 1.0          -- or this much real frame time, whichever comes first
H.frames = 0
H.real_sec = 0
H.gameplay_frames = 0          -- normal GS_STATE_GAME_PLAY frames (see H.frame)
H.handlers = {}                -- name -> function(args, seq) returning a result or H.DEFERRED
H.state_hooks = {}             -- {name=, fn=} called once when the game state changes to `name`
H.pending_hooks = {}           -- {hook=, tries=} hooks of the current state not yet run cleanly
H.HOOK_TRIES = 3               -- attempts (one per frame) before a failing state hook is dropped
H.timers = {}                  -- {tick=fn() -> done, on_error=fn(err)} for multi-frame commands
H.switches = {}                -- startup switches (switches.txt) written by the harness
-- Outcome of each startup stage switch, reported in the heartbeat (QA finding SF-1): name ->
-- "pending" | "done" | "failed: <why>" | "not shown" (gameplay began without the screen) |
-- "unconfirmed: <why>" (a commit that returned no result; "done" at gameplay). The metatable
-- makes dkjson write {} rather than [] when empty.
H.switch_status = setmetatable({}, { __jsontype = "object" })
H.allow_eval = false
H.popup = nil                  -- text of the popup currently up, or nil
H.last_state = ""
H.prev_state = ""            -- the state before last_state (campaign records, issue #68)
H.last_error = nil             -- last Lua error caught by the frame guard (reported in heartbeat)
H.errors = 0
H.override_pending = false
H.DEFERRED = {}                -- sentinel: the handler will reply later (from a timer)
-- seq -> {frame = gameplay frame, t = mission time, state, epoch, dialog} at the moment the
-- bridge took that command; H.reply sends it with the reply as `at` and forgets it, and a
-- cancelled wait forgets it without a reply (H.forget_claim). H.claims_n counts the live entries; H.CLAIMS_MAX bounds
-- what a command that never replies could leave behind (reaching it is logged as an event).
H.claims = {}
H.claims_n = 0
H.CLAIMS_MAX = 1000

-- Raise a refusal the bridge can catch: assert is the standard Lua one (error is not, see above).
-- The message carries msg and hint between \1 markers so run_command can split them again.
-- Replies built from it say kind "refused" (contract C2: the caller's request was not acceptable).
function H.raise(msg, hint)
	assert(false, "\1" .. tostring(msg) .. "\1" .. tostring(hint or ""))
end

-- Like H.raise, but for a failure inside Lua the caller supplied (the lua command): the reply says
-- kind "script_error", which fsoctl maps to its own exit code instead of "refused" (QA SF-18).
function H.raise_script(msg, hint)
	assert(false, "\2" .. tostring(msg) .. "\2" .. tostring(hint or ""))
end

-- True if the engine library `lib` has a function or sublibrary called `name`, asked without the
-- library's own lookup: reading a name a library lacks is a fatal "Could not find index"
-- (scripting/ade.cpp) that no pcall catches, so `lib.name and ...` ends the session on the very
-- build such a guard is for (issue #63). ADE keeps a library's functions and sublibraries in the
-- raw table getmetatable(lib).__ademembers, which rawget reads without that lookup (probed on a
-- 26.1 build 2026-12-18: ui.MultiSync, ui.MultiSync.startCountdown, ba.postGameEvent,
-- engine.addHook present; a made-up name absent; probe-results 28). Virtual variables
-- (ba.MultiplayerMode) are not in that table: never ask this for one. A deprecated function is
-- listed there too (ade.cpp puts a closure there that raises), so present is not the same as
-- callable; none of the names the bridge asks is deprecated (QA FR P2). H.init asks it for a
-- name every build has and says so loudly when the list cannot be read (QA WP-1).
function H.lib_has(lib, name)
	local mt = getmetatable(lib)
	local members = type(mt) == "table" and rawget(mt, "__ademembers")
	return type(members) == "table" and rawget(members, name) ~= nil
end

-- True when the engine is in a multiplayer game: its own answer (base.cpp, already in 3.8.0, read
-- with no check for that reason), not the session's role (QA WP-2: a session with no role can
-- be driven into multiplayer through the menus).
function H.in_multiplayer() return ba.getCurrentMPStatus() ~= "SINGLEPLAYER" end

-- nil, or why a machine has nothing to go on for ship damage (issue #83): the build's hook first
-- (a newer engine fixes that), then its part in the game. `mp` is that part as
-- ba.getCurrentMPStatus() names it, or nil when it is not to be judged. The engine applies
-- damage, and so runs On Ship Damage, only in single player and on the machine that runs a
-- multiplayer game (the hook's description in global_hooks.cpp; shiphit.cpp ship_do_damage:
-- "multiplayer clients don't do damage"): on a client the hook is installed and never called.
-- getCurrentMPStatus asks MASTER first (scripting/api/libs/base.cpp), so a host and a standalone
-- server are MULTIPLAYER_MASTER, and a player hosting a game that a standalone runs is
-- MULTIPLAYER_HOST: a client by this rule (measured on both, probe-results section 32).
-- fsoctl/checks.py judges stopped logs by the same two names (_TOLD_AS; a test compares them).
-- Two callers, two clocks:
--   a damage condition asks about NOW, and only in a mission (H.damage_check): before one, a
--     session that will run its own game still reads as a client (it becomes the master when
--     it creates the game), and a refusal then would be wrong;
--   the ledger asks about the run it describes (H.run_mark.mp, kept when the run is noticed),
--     so its answer does not change when the mission is over.
function H.damage_blind(mp)
	local st = H.hooks_status["On Ship Damage"]
	if st ~= "installed" then
		return "the On Ship Damage hook is not installed here (" .. tostring(st) .. ")"
	end
	if mp == nil or mp == "SINGLEPLAYER" or mp == "MULTIPLAYER_MASTER" then return nil end
	return "this session is a multiplayer client (" .. tostring(mp) .. "): the engine applies "
		.. "damage, and tells scripts of it, only on the machine that runs the game"
end

-- Split an error value from pcall into (message, hint, kind). Errors from H.raise are "refused";
-- H.raise_script and every plain Lua error (a bridge bug, or a runtime error in caller Lua) are
-- "script_error".
function H.decode_error(err)
	local text = tostring(err)
	local msg, hint = string.match(text, "\1(.-)\1(.*)$")
	if msg then return msg, hint, "refused" end
	msg, hint = string.match(text, "\2(.-)\2(.*)$")
	if msg then return msg, hint, "script_error" end
	return text, "bridge or script error", "script_error"
end

-- Count an error caught by one of the bridge's guards; the heartbeat and bridge_info report both.
function H.note_error(err)
	H.errors = H.errors + 1
	local ok, text = pcall(tostring, err)       -- an error object's own __tostring can fail too
	H.last_error = ok and text or "an error that cannot be shown"
end

-- `text` cut to at most n bytes, never inside a UTF-8 character: half of one would make the whole
-- reply that carries it unreadable for fsoctl.
local function cut_text(text, n)
	if #text <= n then return text end
	local cut = string.sub(text, 1, n)
	if string.byte(text, n + 1) >= 128 and string.byte(text, n + 1) < 192 then
		cut = string.gsub(cut, "[\192-\255][\128-\191]*$", "")
	end
	return cut
end

-- The same for the guards around code that writes the event log. What that code was about to write is
-- missing or late, and a reader would take its absence for "it did not happen", so the log says that
-- the bridge failed: one record per place and run (a fault can come back every frame). `where` tells a
-- person where to look; no reader works out from it what may be missing (checks._faulted). A refusal
-- (H.raise) is the answer to a command and no fault.
-- H.faults: place -> error text, this run's; H.track_run empties it where a run begins.
-- H.session_faults: the same for the whole session, never emptied (it has one entry a place), for the
-- replies that read the log (cover). WHY not by run there: a read can start in one run and end in the
-- next, or lie before the first, and each way of working out whose faults to name left a read that
-- came back empty and said nothing (issue #105 QA WP-1, FR-1). Returns the error's text.
H.faults, H.session_faults = {}, {}
-- This run's faults, for the replies about one run (damage, summary): none before the first run (what
-- failed in the menus is not of a run), unless noticing that run is what fails.
function H.faults_of_run()
	return (H.run_mark.mission ~= nil or H.faults.run ~= nil) and H.faults or {}
end
function H.record_fault(where, err)
	H.note_error(err)
	local text, _, kind = H.decode_error(H.last_error)
	if kind == "refused" or H.faults[where] then return text end
	H.faults[where] = cut_text(text, 200)
	H.session_faults[where] = H.faults[where]
	H.log_event("bridge_fault", { where = where, error = H.faults[where] })
	-- a standalone has no paced write, and the end hook that would write may be what failed
	if H.switches.multi_role == "standalone" then H.flush_copies() end
	return text
end

-- Read a whole file from the channel folder; nil if it does not exist or cannot be opened.
local function read_all(name)
	local f = cf.openFile(name, "r", H.DIR)
	if not (f and f:isValid()) then return nil end
	local s = f:read("*a")
	f:close()
	return s
end
H.read_all = read_all

-- Write a file so readers never see half of it: write a temp name, then rename over the target.
-- No delete first: cf.renameFile is rename(2) (cfile.cpp cf_rename), which replaces an existing
-- target atomically on Linux, so readers always find either the old file or the new one. Deleting
-- first left a gap with no ready.json, which status read as "no heartbeat" (QA finding XK-6).
-- The rename's return value is not used: the engine inverts it (see run_command).
-- On Windows the C library's rename() refuses to replace an existing file, and cf_rename is that
-- rename(): the first Windows session (2026-11-16) wrote ready.json once and never again. So if
-- the temp file is still there after the rename, the target is deleted and the rename tried once
-- more. Only that path has a moment with no target; Linux never takes it. A reader that has the
-- target open at that moment makes the delete fail on Windows; the write is then skipped and the
-- next frame's write replaces it.
local function write_atomic(name, text)
	local tmp = name .. ".tmp"
	-- "wb", not "w": cfopen adds b only to modes with r, a or +, so "w" is text mode on Windows,
	-- where each "\n" takes two bytes; a debug or FastDebug engine's cftell then Asserts that
	-- ftell matches its own byte count, a fatal dialog on the first chunk write (QA FR5-1)
	local f = cf.openFile(tmp, "wb", H.DIR)
	if not (f and f:isValid()) then return false end
	-- A full disk does not fail the open, only the write: f:write counts the pieces it wrote (one
	-- here, even when only part of the text fit), f:flush is false when buffered data could not
	-- reach the disk, and f:seek() is the bytes the write actually took (cftell), which catches a
	-- disk that fills partway through a large write; close reports nothing (file.cpp). Without
	-- these checks a truncated file was renamed over the good one and reported success (QA FR3-2,
	-- FR4-1).
	local wrote = f:write(text) == 1 and f:flush() and f:seek() == #text
	f:close()
	if not wrote then
		cf.deleteFile(tmp, H.DIR)
		return false
	end
	cf.renameFile(tmp, name, H.DIR)
	if cf.fileExists(tmp, H.DIR) then
		cf.deleteFile(name, H.DIR)
		cf.renameFile(tmp, name, H.DIR)
	end
	return cf.fileExists(name, H.DIR) and not cf.fileExists(tmp, H.DIR)
end
H.write_atomic = write_atomic

-- Name of the current game state, e.g. "GS_STATE_MAIN_MENU".
function H.state_name()
	local st = ba.getCurrentGameState()
	-- gamestate has no Lua isValid() before #7761 (26.0.1 and older); Name is "" for an invalid handle.
	if st and st.Name ~= "" then return st.Name end
	return "none"
end

-- Write the reply for command `seq`: ok=true with a result, or ok=false with an error, a hint and
-- a kind ("refused" unless given; see H.decode_error and contract C2).
function H.reply(seq, ok, payload, hint, kind)
	local body
	if ok then
		body = { seq = seq, ok = true, result = payload }
	else
		body = { seq = seq, ok = false, error = tostring(payload), hint = hint or "",
		         kind = kind or "refused" }
	end
	-- When the bridge took the command (see H.claims), so the journal can record the frame and
	-- mission time an action ran at, and replay can run it at the same one.
	body.at = H.claims[seq]
	H.forget_claim(seq)
	write_atomic(string.format("res-%06d.json", seq), json.encode(body))
end

-- Register fn to run once each time the game enters the state called `name`. `switch` names the
-- startup switch the hook carries out, so a hook that keeps failing marks that switch failed.
function H.on_state(name, fn, switch)
	H.state_hooks[#H.state_hooks + 1] = { name = name, fn = fn, switch = switch }
end

-- Record a stage switch's outcome; a failure also counts as a bridge error, so the heartbeat's
-- errors / last_error show it without a bridge_info call.
function H.set_switch(name, outcome)
	H.switch_status[name] = outcome
	if string.sub(outcome, 1, 7) == "failed:" then H.note_error(name .. " " .. outcome) end
end

-- Ask for an override on this dialog frame (used together with hv.Submit by popup handling).
function H.request_popup_override()
	H.override_pending = true
end

-- Called by the table's +Override block on dialog frames: true once after a request, then false.
function H.take_popup_override()
	local o = H.override_pending
	H.override_pending = false
	return o
end

-- The installed bridge's version: the hash fsoctl's bridge_install writes into the bridge mod's
-- data/text folder (contract C5), so bridge_info shows which copy the engine actually loaded (QA
-- finding TA-17). Read through the cf path type "data/text", which finds the file in the bridge
-- mod (first in -mod). NOT data/scripts: the engine indexes only .lua/.lc/.fnl files there
-- (cfile.cpp:86), so a .txt in that folder is invisible to cf; data/text indexes .txt
-- (cfile.cpp:56). "unknown" when the file is missing or unreadable.
local function read_version()
	local ok, text = pcall(function()
		local f = cf.openFile("fsoharness-version.txt", "r", "data/text")
		if not (f and f:isValid()) then return nil end
		local s = f:read("*a")
		f:close()
		return s
	end)
	local v = ok and type(text) == "string" and string.match(text, "^%s*(.-)%s*$")
	if v and v ~= "" then return v end
	return "unknown"
end

-- The stage switches the bridge itself carries out; each starts "pending" when it is on.
local function init_switch_status()
	if H.switches.pilot_mode == "create" then H.switch_status.pilot_mode = "pending" end
	if H.switches.skip_command_briefing then H.switch_status.skip_command_briefing = "pending" end
	if H.switches.skip_briefing then H.switch_status.skip_briefing = "pending" end
	if H.switches.multi_role == "client" then H.switch_status.multi_join = "pending" end
	if type(H.switches.multi_mission) == "string" then H.switch_status.multi_mission = "pending" end
	if H.switches.campaign then H.switch_status.campaign = "pending" end
end

-- On Game Init: read the startup switches and the eval opt-in the harness left in the channel.
function H.init()
	H.VERSION = read_version()
	local sw = read_all("switches.txt")
	if sw then H.switches = json.decode(sw) or {} end
	H.allow_eval = cf.fileExists("allow_eval", H.DIR)
	init_switch_status()
	if not H.lib_has(ba, "postGameEvent") then
		H.note_error("the engine's library member lists cannot be read here, so every optional "
			.. "name the bridge asks about reads as missing (H.lib_has; probe-results 28)")
	end
	H.install_hooks()
	-- every script in the engine shares this Lua state, so a seeded launch seeds math.random too;
	-- On Load Complete seeds it again for each mission (H.reseed_lua)
	if tonumber(H.switches.seed) then math.randomseed(tonumber(H.switches.seed)) end
end

-- Take, read and run one command file; any failure becomes an error reply, never a Lua error.
-- WHY take it by renaming first: a caller that times out withdraws its command by renaming it to
-- .withdrawn and then reports "it did not run" (channel.py, QA finding SL-6). If the bridge read
-- first, the caller's rename could still succeed after the read and the command would run anyway.
-- With rename-then-read exactly one rename wins. cf.renameFile's return value is inverted in this
-- engine (it returns cf_rename(...) != 0 and success is 0, cfile.cpp; probed 2026-10-12), so the
-- claim is judged by whether the claimed name exists, which holds whichever way that is fixed.
local function run_command(name)
	local taken = name .. ".run"
	cf.renameFile(name, taken, H.DIR)
	if not cf.fileExists(taken, H.DIR) then return end   -- withdrawn by the caller first
	local text = read_all(taken)
	cf.deleteFile(taken, H.DIR)
	local cmd = text and json.decode(text)
	if type(cmd) ~= "table" or not cmd.seq then return end
	H.claim(cmd.seq)
	local handler = H.handlers[cmd.cmd]
	if not handler then
		H.reply(cmd.seq, false, "unknown command " .. tostring(cmd.cmd), "see `fsoctl --help`")
		return
	end
	local ok, result = pcall(handler, cmd.args or {}, cmd.seq)
	if ok then
		if result ~= H.DEFERRED then H.reply(cmd.seq, true, result) end
	else
		H.reply(cmd.seq, false, H.decode_error(result))
	end
end

-- Run every waiting command file in sequence-number order (gaps are fine: a caller that timed
-- out withdraws its file, so the bridge must not wait for a missing number).
local function poll_commands()
	-- Only command files: replies nobody collected (a caller that timed out) would otherwise make
	-- this per-frame scan grow (QA finding SL2-8). The filter must start with * (cfile.cpp
	-- listFiles); folder files are matched with fnmatch, so "*cmd-*.json" selects cmd-N.json.
	local files = cf.listFiles(H.DIR, "*cmd-*.json")
	if not files then return end
	local pending = {}
	for _, f in ipairs(files) do
		local n = string.match(f, "^cmd%-(%d+)%.json$")
		if n then pending[#pending + 1] = { n = tonumber(n), f = f } end
	end
	table.sort(pending, function(a, b) return a.n < b.n end)
	-- forget first sightings of held files a caller has since withdrawn (bounds H.hold_seen)
	local listed = {}
	for _, p in ipairs(pending) do listed[p.f] = true end
	for f in pairs(H.hold_seen) do if not listed[f] then H.hold_seen[f] = nil end end
	for _, p in ipairs(pending) do
		-- A command held for a frame or mission time (replay) stays unclaimed until then, so a
		-- caller that gives up can still withdraw it and know it never ran. Later commands wait
		-- behind it: they were issued after it.
		local h = H.held(p.f)
		if h == true then break end
		if h ~= "dropped" then run_command(p.f) end
	end
end

-- Advance multi-frame commands; a timer returns true when it has finished (and replied). A timer
-- that raises is dropped, and its on_error (if any) runs so the command can release what it holds
-- and answer its caller (QA findings SL-5 / CR-10: a failing pilot tick used to leave the player's
-- controls locked and the caller waiting for a reply that never came).
-- Not re-entered: an engine call inside a tick can open a modal popup, whose loop runs dialog
-- frames and so this function again; a nested pass would tick the same timers inside the outer
-- one's call and its `keep` would then be overwritten by the outer one's, losing any timer a
-- command added meanwhile (issue #89 QA FR-4). Timers added during the pass are appended to the
-- table being walked, so ipairs reaches and keeps them. So no timer runs while a popup opened
-- from inside a tick is up (none needs to: answer_popup and dismiss_popups act in handle_popup,
-- outside this pass). H.in_dialog and H.popup are put back after each tick: a nested dialog
-- frame set them. `ticking` is file-local so no other code (agent Lua included) can leave it set.
local ticking = false
local function tick_timers()
	if ticking then return end
	ticking = true
	local outer_dialog, outer_popup = H.in_dialog, H.popup
	local keep = {}
	for _, t in ipairs(H.timers) do
		local ok, done = pcall(t.tick)
		H.in_dialog, H.popup = outer_dialog, outer_popup
		if not ok then
			H.record_fault("timer", done)
			if t.on_error then
				local ok2, err2 = pcall(t.on_error, done)
				if not ok2 then H.record_fault("timer", err2) end
			end
		elseif not done then
			keep[#keep + 1] = t
		end
	end
	H.timers = keep
	ticking = false
end

-- Run the current state's hooks that have not yet run cleanly, each in its own pcall so one
-- failing hook neither skips the others nor the rest of the frame (QA finding SF-1). A failing
-- hook is tried again on the next frames, up to H.HOOK_TRIES times, then its switch is marked
-- failed.
local function run_pending_hooks()
	local keep = {}
	for _, p in ipairs(H.pending_hooks) do
		local ok, err = pcall(p.hook.fn)
		if not ok then
			p.tries = p.tries + 1
			-- at the first try: leaving the state drops the hook, and with it the campaign record it
			-- was to write
			H.record_fault("state", err)
			if p.tries < H.HOOK_TRIES then
				keep[#keep + 1] = p
			elseif p.hook.switch then
				H.set_switch(p.hook.switch, "failed: " .. (H.decode_error(err)))
			end
		end
	end
	H.pending_hooks = keep
end

-- Queue the registered state hooks when the state name changes (polled each frame, which the
-- probes showed is reliable; On State Start can run after the first frame of the new state), then
-- run whatever is still pending. Leaving a state drops its unfinished hooks.
local function check_state_change()
	local name = H.state_name()
	if name ~= H.last_state then
		H.log_event("state", { from = H.last_state, to = name })
		H.prev_state, H.last_state = H.last_state, name
		-- now, not at the next paced write: a crash while loading must still leave its records
		H.flush_copies()
		H.pending_hooks = {}
		for _, h in ipairs(H.state_hooks) do
			if h.name == name then H.pending_hooks[#H.pending_hooks + 1] = { hook = h, tries = 0 } end
		end
		-- Every startup stage lies before gameplay, so a switch still pending now is for a screen
		-- this run never showed (no command briefing in the mission, say), not one in progress
		-- (QA finding CR2-9).
		if name == "GS_STATE_GAME_PLAY" then
			for k, v in pairs(H.switch_status) do
				if v == "pending" then H.switch_status[k] = "not shown" end
				-- a commit that could not say whether it worked did (commit_and_report)
				if string.sub(v, 1, 12) == "unconfirmed:" then H.switch_status[k] = "done" end
			end
		end
	end
	run_pending_hooks()
end

-- Write ready.json on the first frame, then whenever H.HEARTBEAT_EVERY frames or H.HEARTBEAT_SEC
-- of real frame time have passed since the last write, whichever comes first. WHY the time rule:
-- fsoctl treats a heartbeat older than 5 s as a hung engine, and below 6 fps 30 frames take
-- longer than that (7.5 s at 4 fps), so a slow but healthy engine would read as hung (QA SL2-3).
local heartbeat
local since_hb = { frames = 0, sec = 0 }
local function maybe_heartbeat()
	if H.frames == 1 or since_hb.frames >= H.HEARTBEAT_EVERY or since_hb.sec >= H.HEARTBEAT_SEC then
		since_hb.frames, since_hb.sec = 0, 0
		heartbeat()
	end
	-- Frames first: if the time read fails, the frame rule still keeps the heartbeat going.
	since_hb.frames = since_hb.frames + 1
	since_hb.sec = since_hb.sec + (ba.getRealFrametime() or 0)
end

function heartbeat()
	write_atomic("ready.json", json.encode({
		version = H.VERSION, frame = H.frames, state = H.state_name(), run_epoch = H.run_epoch,
		run_frames = H.run_frames(),
		mission_time = mn.getMissionTime(), mission = H.run_name(),
		popup = H.popup or json.null, errors = H.errors, last_error = H.last_error or json.null,
		switches = H.switch_status, telemetry_on = H.telem.on,
		gameplay_frames = H.gameplay_frames, events_next = H.evlog.next,
	}))
end

-- Everything the bridge does in one frame. in_dialog is true when called from On Dialog Frame.
-- Popups seen, oldest first, bounded; rewritten whole to popups.txt (append mode is unsafe).
H.popups = {}
H.POPUP_LOG_MAX = 200
H.pending_popup_choice = nil   -- set by the answer_popup command, used on the next dialog frame

local function log_popup(text, choice)
	H.popups[#H.popups + 1] = json.encode({ frame = H.frames, state = H.state_name(),
	                                        text = text, choice = choice })
	if #H.popups > H.POPUP_LOG_MAX then table.remove(H.popups, 1) end
	write_atomic("popups.txt", table.concat(H.popups, "\n") .. "\n")
end

-- On a dialog frame: answer the popup if the harness asked to (answer_popup) or if the session
-- was launched with dismiss_popups (button 0, the first button). Submit alone is not enough; the
-- override request makes the engine keep our choice (probe results section 2).
local function handle_popup()
	local choice = H.pending_popup_choice
	-- The join screen's "Joining netgame" box has one button, Cancel (multiui.cpp:1000):
	-- dismissing it abandons the join (probe-results 21.1), so dismiss_popups leaves it alone.
	-- An explicit answer_popup still works, which is how an agent cancels a stuck join.
	-- Prefix match (QA XFK-4): a build that changes the text's casing or punctuation must not
	-- turn the guard into a join-cancel loop. A translated game shows its own text for the box
	-- (XSTR 1500, multiui.cpp), so that one is looked for too (issue #105). ba.XSTR is older
	-- (2017) than the popup hook this runs from.
	local joining = false
	if choice == nil and H.switches.dismiss_popups and H.popup ~= nil then
		local own = ba.XSTR("Joining netgame", 1500, false)
		joining = string.sub(H.popup, 1, 7) == "Joining"
			or (own ~= "" and string.sub(H.popup, 1, #own) == own)
	end
	if choice == nil and H.switches.dismiss_popups and not joining then
		choice = 0
	end
	if choice == nil then return end
	H.pending_popup_choice = nil
	log_popup(H.popup, choice)
	hv.Submit(choice)
	H.request_popup_override()
end

-- Startup and stage events (pilot created, briefing skipped...), bounded, shown by bridge_info.
H.events = {}
H.EVENT_LOG_MAX = 50
function H.event(text)
	H.events[#H.events + 1] = string.format("frame %d %s: %s", H.frames, H.state_name(), text)
	if #H.events > H.EVENT_LOG_MAX then table.remove(H.events, 1) end
end

-- Write both disk copies now, each in its own pcall (an error in one must not skip the other; QA
-- SL-7). Called by paced_write, at a state change, mission end, final_look and the stop's look,
-- and before an agent command that can end the engine.
function H.flush_copies()
	local ok, err = pcall(H.flush_evfile)
	if not ok then H.note_error(err) end
	ok, err = pcall(H.flush_trace)
	if not ok then H.note_error(err) end
end

local function frame_body(in_dialog)
	H.in_dialog = in_dialog
	-- Normal gameplay frames map one to one to profiling.csv rows (the engine times exactly the
	-- gameplay frame flips; popups run their own loop), so frame_stats cuts its window by this
	-- count. Mission time does not line up: one probe (2026-10-12) read 1.8 s just after gameplay
	-- began. Counted here, inside the frame's pcall, because reading the state can fail (CR2-7).
	if not in_dialog and H.state_name() == "GS_STATE_GAME_PLAY" then
		H.gameplay_frames = H.gameplay_frames + 1
		-- Own pcalls: neither may stop the commands and timers below (QA SF-2).
		local ok, err = pcall(H.track_run, true)
		if not ok then H.record_fault("run", err) end
		H.telemetry_frame()
		ok, err = pcall(H.observe_frame)
		if not ok then H.record_fault("frame", err) end
	end
	-- A frame outside a mission: the goal and event lists are no longer the watched run's (a
	-- debriefing has rewritten them, or another mission's are loaded), so no final look after
	-- it. The real one is taken inside the engine's state change, before any frame (even the two
	-- flips of a multiplayer exit to PXO run no On Frame: gr_flip skips it in GAME_PLAY with the
	-- mission off, 2d.cpp; read from source). This is
	-- for a run left WITHOUT a level close (a debriefing posted from the pause screen), whose
	-- mark would otherwise stand until some later mission's close. Such a run has ended, too: the
	-- next mission's first frame is a new run whatever its name and clock (QA SL-1, XA-1).
	if not mn.isInMission() then H.poll_mark.final, H.run_mark.ended = true, true end
	if in_dialog then
		H.popup = (hv.Text and tostring(hv.Text)) or "(popup without text)"
	else
		H.popup = nil
		-- State hooks only on normal frames: acting on a state (e.g. selecting a pilot) while
		-- a popup is still up would run game code underneath a modal dialog.
		check_state_change()
	end
	poll_commands()
	tick_timers()
	if in_dialog then handle_popup() end
end

-- The one paced write of the disk copies (issue #14): on every frame, gameplay or not, a popup or
-- not, at most once per H.WRITE_EVERY_REAL_SEC of real time. After frame_body, so this frame's
-- checkpoint and records go too; in its own pcall in H.frame, so a raise anywhere in the frame
-- cannot skip it (QA FR14-1). (Before #14 gameplay frames wrote per mission second; one site now,
-- so a popup over gameplay cannot leave checkpoints in memory, QA CR14-1/2, TA14-1, XFA-1.)
local function paced_write()
	local now = H.now_real()
	if now - (H.written_at or -math.huge) >= H.WRITE_EVERY_REAL_SEC then
		H.written_at = now
		H.flush_copies()
	end
end

-- Hook entry point: the whole frame is guarded so a bridge bug can never become an engine error.
-- The heartbeat has its own pcall: it is the only thing that tells the harness the bridge is alive
-- and what went wrong, so an error in the frame's work must not stop it (QA SF-1). It is written
-- AFTER that work (in its own pcall either way), so it carries this frame's gameplay count and
-- run: written first, a restart's first frame published the new mission clock with the old
-- run's epoch and frame count, and an input journaled from it pointed at the wrong run (issue
-- #31 QA XFA-2).
function H.frame(in_dialog)
	H.frames = H.frames + 1
	-- Fallback clock for H.now_real when time.getCurrentTime is missing: summed frame times.
	local okr, dt = pcall(ba.getRealFrametime)
	if okr and type(dt) == "number" then H.real_sec = H.real_sec + dt end
	local ok, err = pcall(frame_body, in_dialog)
	if not ok then H.record_fault("frame", err) end
	ok, err = pcall(paced_write)
	if not ok then H.note_error(err) end
	ok, err = pcall(maybe_heartbeat)
	if not ok then H.note_error(err) end
end

H.handlers.ping = function() return { pong = true, frame = H.frames } end

-- What the bridge believes about itself: lets the harness confirm the startup files arrived.
H.handlers.bridge_info = function()
	return { version = H.VERSION, switches = H.switches, allow_eval = H.allow_eval,
	         errors = H.errors, last_error = H.last_error or json.null, events = H.events,
	         telemetry_on = H.telem.on,
	         switch_status = H.switch_status, hooks = H.hooks_status }
end

H.handlers.basic_state = function()
	return { state = H.state_name(), mission_time = mn.getMissionTime(),
	         mission = H.run_name() }
end

H.handlers.quit = function()
	-- From the pause screen the quit closes no mission, so the run gets the look a stop would
	-- give it first (issue #32 QA FR-7); errors in it are the look's, never the quit's.
	local ok, look = pcall(H.handlers.closing_look)
	if not ok then
		H.record_fault("look", look)
		look = { looked = false, failed = H.decode_error(look) }
	end
	ba.postGameEvent(ba.GameEvents["GS_EVENT_QUIT_GAME"])
	return { closing_look = look }
end

H.handlers.answer_popup = function(args)
	if not H.popup then
		H.raise("no popup is open (state " .. H.state_name() .. ")", "check the heartbeat's popup field")
	end
	H.pending_popup_choice = args.choice or 0
	return { answered = H.popup, choice = H.pending_popup_choice }
end

-- ---- game state, sexps, opt-in Lua and events (Task 11) ----------------------------------------

local function vec(v) return { v.x, v.y, v.z } end

-- Read a value through pcall so a plain Lua error (e.g. indexing a nil handle) costs one field,
-- not the whole report. pcall cannot catch engine-raised errors, so only fields every ship has
-- are read this way.
local function try(fn, fallback)
	local ok, v = pcall(fn)
	if ok and v ~= nil then return v end
	return fallback
end

-- The player's ship handle, or nil. hv.Player is "the player object ... Does not need to be a
-- ship" (engine scripting.cpp): once the dead player's ship is deleted the engine retypes it to
-- OBJ_GHOST (object.cpp obj_delete) and the handle stays valid, so isValid() alone let a state
-- poll read HitpointsMax off a ghost, and that engine-raised error aborted the engine (Playing
-- Judas batch, 2026-10-15). getBreedName() is on every object handle.
function H.player_ship()
	local p = hv.Player
	if p and p:isValid() and p:getBreedName() == "Ship" then return p end
	return nil
end

-- One ship as the state report shows it. A field that cannot be read is null, never a made-up
-- 0 / false / "?" that reads like a real value (QA finding SF-15: an unreadable hull showed as 0%).
local function ship_entry(s)
	local maxhp = try(function() return s.HitpointsMax end, nil)
	local shields_max = try(function() return s.Shields.CombinedMax end, nil)
	local entry = {
		name = s.Name, class = try(function() return s.Class.Name end, json.null),
		team = try(function() return s.Team.Name end, json.null),
		pos = vec(s.Position), fvec = try(function() return vec(s:getfvec(true)) end, json.null),
		hull_pct = json.null, shield_pct = json.null,
		dying = try(function() return s:isDying() end, json.null),
		orders = try(function() return #s.Orders end, json.null),
		target = json.null,
	}
	-- Target returns a ship-typed handle only when the target is a ship (ade_set_object_with_breed);
	-- reading .Name on a plain object handle would be a fatal engine-raised error.
	local t = s.Target
	if t and t:isValid() and t:getBreedName() == "Ship" then entry.target = t.Name end
	if maxhp and maxhp > 0 then
		entry.hull_pct = try(function() return s.HitpointsLeft * 100 / maxhp end, json.null)
	end
	-- A ship without shields has CombinedMax 0: its shield_pct stays null (nothing to measure).
	if shields_max and shields_max > 0 then
		entry.shield_pct = try(function() return s.Shields.CombinedLeft * 100 / shields_max end,
		                       json.null)
	end
	return entry
end

-- Sexp string quoting for a name the caller gave us. run_sexp turns a single ! into " before
-- parsing (sexp.cpp run_sexp, "HACK: ! -> \""), and " is the real string delimiter, so a name
-- holding ! or " ends the string early and the rest of the name is parsed as sexp text: that is
-- how QA finding SA-1 ran script-eval-num through a wait_for event name on a session without
-- --allow-eval (confirmed on the engine). ( and ) are refused as well so a name can never open or
-- close an expression, and control characters because a name never needs them.
-- Names of 32 bytes or more are refused too: the engine cuts a quoted string token to 31 bytes
-- (TOKEN_LENGTH 32, globals.h; get_sexp in sexp.cpp, with only a warning), so a longer event
-- name would be compared cut short and read "pending" for good, or read another event whose
-- name is that prefix (issue #32 QA FR-1). Ship and wing names are under 32 already
-- (NAME_LENGTH). It also keeps every text the name reads build far below the engine's 8192-byte
-- buffer, past which the engine ends (QA SA-1/SL-4); event names have no length limit in a
-- mission, so such an event is listed as unwatched.
H.NAME_MAX_BYTES = 32
local function quoted(name)
	name = tostring(name)
	if name == "" or string.find(name, '[!"()%c]') then
		H.raise("name cannot be used in a sexp: " .. string.format("%q", name),
		        'names containing ! " ( ) or control characters are refused')
	end
	if #name >= H.NAME_MAX_BYTES then
		H.raise("name cannot be used in a sexp: " .. #name .. " bytes long",
		        "names of " .. H.NAME_MAX_BYTES .. " bytes or more are refused")
	end
	return "!" .. name .. "!"
end
H.quoted = quoted

-- Longest sexp text the bridge passes on. run_sexp copies the text into an 8192-byte buffer with
-- strcpy_s (sexp.cpp run_sexp), and an overflow there is a fatal Error(), which aborts the engine
-- under -noninteractive. The margin leaves room for the "( when ( true ) ... )" runSEXP adds.
H.SEXP_MAX = 8000

-- One line in the engine's debug log for every Lua-running action the bridge carries out (QA
-- finding SA-8): the Python side audits what it sends, this records what actually ran, including
-- a command file written into the channel by something other than fsoctl. ba.println is compiled
-- out of release builds (base.cpp, #ifndef NDEBUG), so only debug builds carry these lines.
function H.audit(kind, text)
	local line = string.gsub(string.sub(tostring(text), 1, 200), "%c", " ")
	pcall(ba.println, "FSOH-AUDIT " .. kind .. " " .. line)
end

-- Where the bridge evaluates sexp text a caller wrote (the sexp command and the goal/expression
-- checks): the eval opt-in is checked on the final text, not on the pieces. The bridge's own
-- name reads (H.event_status; destroyed and departed in check_in_mission) go straight to
-- mn.evaluateSEXP: a fixed operator and a name quoted() let through (no ! " ( ), under 32
-- bytes) run no Lua, so they need neither the gate nor this length check (issue #32 item 6,
-- QA SA-2/CR-5). mode: "eval" (boolean), "number" or "run" (inside a when).
function H.eval_sexp(expr, mode)
	if type(expr) ~= "string" then H.raise("a sexp must be text", 'e.g. "( true )"') end
	if #expr >= H.SEXP_MAX then
		H.raise("sexp is " .. #expr .. " characters; the engine's limit is about 8190",
		        "split it into smaller expressions")
	end
	if H.runs_script(expr) then
		if not H.allow_eval then
			H.raise("this sexp runs Lua, which is off for this session", "relaunch with --allow-eval")
		end
		H.audit("sexp-script", expr)
	end
	if mode == "run" then return mn.runSEXP(expr) end
	if mode == "number" then return mn.evaluateNumericSEXP(expr) end
	return mn.evaluateSEXP(expr)
end

-- True when `handle` is valid and carries exactly this name (case aside). The engine's name
-- indexers fall back to atoi(name) as a 1-based index (mission.cpp ADE_INDEXER for Events, Wings,
-- ShipRegistry), so "2" would find the second event; comparing .Name rules that out.
local function named(handle, name)
	return handle ~= nil and handle:isValid() and string.lower(handle.Name) == string.lower(name)
end

-- Refuse unless the mission has an event with this name (QA finding SF-2: a misspelled event used
-- to read as "pending" until the caller's timeout).
function H.require_event(name)
	name = tostring(name)
	if not named(mn.Events[name], name) then
		H.raise("no event named " .. name, "list events with `fsoctl state`")
	end
	return name
end

-- Refuse unless a ship (present, destroyed, departed or not yet arrived: the ship registry keeps
-- them all, mission.cpp "all ships parsed, created, or exited") or a wing has this name.
function H.require_ship(name)
	name = tostring(name)
	if not (named(mn.ShipRegistry[name], name) or named(mn.Wings[name], name)) then
		H.raise("no ship named " .. name, "wings count too; list ships with `fsoctl state`")
	end
	return name
end

-- An event's status, asked with the bridge's own fixed operators. Not through H.eval_sexp: these
-- texts run no Lua whatever the name says (the operator is fixed, and quoted() refuses the
-- characters that could close the name's string), so the eval gate and its audit line have
-- nothing to guard. Through the gate, an event whose name holds the letters "eval" was never
-- looked at without allow_eval, and with it wrote two audit lines a look (issue #32 item 6).
function H.event_status(name)
	local q = quoted(H.require_event(name))
	if mn.evaluateSEXP("( is-event-true-delay " .. q .. " 0 )") then return "true" end
	if mn.evaluateSEXP("( is-event-false-delay " .. q .. " 0 )") then return "false" end
	return "pending"
end

-- mission_goal.isGoalSatisfied: 0 failed, 1 complete, 2 incomplete (scripting.lua). Any other
-- value reads as "unknown", never as a guessed status (QA finding TA-12: the old `or
-- "incomplete"` fallback hid a broken map behind the most common answer).
H.GOAL = { [0] = "failed", [1] = "complete", [2] = "incomplete" }
function H.goal_text(g)
	return H.GOAL[g.isGoalSatisfied] or "unknown"
end

-- The ships, goals and events of the state reply, one slice each: entries offset + 1 to
-- offset + limit. <list>_total and <list>_truncated tell a reader (compare, an agent) that more
-- follow the slice. Ships said so since QA SF-15 / SF-12; goals and events said nothing, so a
-- mission with more than `limit` of them looked complete (issue #33). WHY an offset as well as
-- the flag: the limit is capped (fsoctl: 1000), and a flag alone would say "there is more"
-- with no way to read it. A long list is read by asking again with offset = offset + limit
-- until <list>_truncated is false.
local function add_lists(out, args)
	-- at least 1: with a limit of 0 every slice is empty and "more follow" never turns false
	local limit = math.max(1, math.floor(tonumber(args.limit) or 200))
	local offset = math.max(0, math.floor(tonumber(args.offset) or 0))
	out.offset = offset
	local function last(total) return math.min(total, offset + limit) end
	if args.ships ~= false then
		local total = #mn.Ships
		for i = offset + 1, last(total) do out.ships[#out.ships + 1] = ship_entry(mn.Ships[i]) end
		out.ships_total = total
		out.ships_truncated = total > offset + limit
	end
	if args.goals ~= false then
		local total = #mn.Goals
		for i = offset + 1, last(total) do
			local g = mn.Goals[i]
			out.goals[#out.goals + 1] = { name = g.Name, status = H.goal_text(g) }
		end
		out.goals_total = total
		out.goals_truncated = total > offset + limit
	end
	if args.events ~= false then
		local total = #mn.Events
		for i = offset + 1, last(total) do
			local e = mn.Events[i]
			-- One event whose name cannot go into a sexp (see quoted) reports "unknown" instead of
			-- failing the whole report (QA finding CR-12).
			local ok, st = pcall(H.event_status, e.Name)
			out.events[#out.events + 1] = { name = e.Name, status = ok and st or "unknown" }
		end
		out.events_total = total
		out.events_truncated = total > offset + limit
	end
end

H.handlers.state = function(args)
	local out = { state = H.state_name(), mission = H.run_name(),
	              mission_time = mn.getMissionTime(), paused = H.state_name() == "GS_STATE_GAME_PAUSED",
	              popup = H.popup or json.null, ships = {}, goals = {}, events = {}, player = json.null }
	if not mn.isInMission() then return out end
	local me = H.player_ship()
	if me then
		out.player = ship_entry(me)
		out.player.collision = H.recent_collision() or json.null
		out.player.collisions_total = H.collisions_total
		out.player.touching = H.touching()
		out.player.collision_errors = H.collision_errors
	end
	add_lists(out, args)
	return out
end

-- True when a sexp may run Lua (script-eval*, multi-eval): held to the same opt-in as the lua
-- command (the Python side checks too, and audits). Any text containing "eval" counts: FSO treats
-- a token as an operator only on an exact name match (sexp.cpp get_operator_index) and no alias
-- maps to these, so any expression able to run one contains that text.
function H.runs_script(expr)
	return string.find(string.lower(expr), "eval", 1, true) ~= nil
end

H.handlers.sexp = function(args)
	local mode = args.mode or "eval"
	-- Eval gate first, so a Lua-running sexp is refused the same way in and out of a mission.
	if H.runs_script(tostring(args.expr or "")) and not H.allow_eval then
		H.raise("this sexp runs Lua, which is off for this session", "relaunch with --allow-eval")
	end
	-- In the menus, before a mission is loaded, the engine evaluated even ( true ) as false
	-- (probe-results section 16), so refuse rather than return a silently wrong answer.
	if not mn.isInMission() then
		H.raise("sexps need a running mission (state " .. H.state_name() .. ")",
		        "launch with --mission, or wait until the state is GS_STATE_GAME_PLAY")
	end
	-- any sexp can act (eval and number modes run action operators too: mission.cpp
	-- evaluateSEXP calls run_sexp) and so end the engine with a fatal Error: the disk copies
	-- first, so the crash costs none of the last real second (issue #14 QA SL-1, FR14-2). Nearly
	-- free when nothing waits: both flushes return at once.
	H.flush_copies()
	local value = H.eval_sexp(args.expr, mode)
	local out = { value = value }
	-- The engine answers false (eval) or 0 / NaN (number) for an expression it could not parse,
	-- the same as a real false or 0 (probed 2026-10-12: an unbalanced expression and an unknown
	-- operator; run_sexp only logs a Warning). Say so whenever the answer could be that case (SF-2).
	if (mode ~= "number" and mode ~= "run" and value == false)
			or (mode == "number" and (value == 0 or value ~= value)) then
		out.note = "this answer is also what the engine returns when the expression did not parse;"
			.. " a debug build's fs2_open.log shows a sexp warning in that case"
	end
	return out
end

local function require_eval()
	if not H.allow_eval then
		H.raise("free-form Lua and raw events are off for this session", "relaunch with --allow-eval")
	end
end

H.handlers.lua = function(args)
	require_eval()
	local fn, err = loadstring(tostring(args.code))
	if not fn then H.raise_script("compile error: " .. tostring(err), "Lua 5.1 syntax") end
	H.audit("lua", args.code)
	-- The chunk sees the normal globals, except error() raises a catchable script error instead of
	-- the engine's fatal forwarder. Engine-raised errors (a missing field on a handle) stay fatal.
	setfenv(fn, setmetatable({ error = function(m) H.raise_script(m, "error() in your Lua") end },
	                         { __index = _G, __newindex = _G }))
	H.flush_copies()      -- an engine-raised error ends the session: the disk copies first (SL-1)
	return { value = tostring(fn()) }
end

-- States the engine accepts GS_EVENT_END_GAME from; from any other it calls Error(), which ends a
-- -noninteractive session (freespace.cpp game_process_event; the paused screen is one, and it is
-- where `advance` leaves a mission). Issue #68 QA FR4-2. The two events game_process_event has
-- no case for reach its default Error() from every state (QA FR5-2).
H.EVENTS_THAT_END_THE_ENGINE = { GS_EVENT_TOGGLE_FULLSCREEN = true, GS_EVENT_TOGGLE_GLIDE = true }
H.END_GAME_FROM = { GS_STATE_GAME_PLAY = true, GS_STATE_DEATH_DIED = true,
                    GS_STATE_DEATH_BLEW_UP = true, GS_STATE_DEBRIEF = true,
                    GS_STATE_MULTI_DOGFIGHT_DEBRIEF = true }

H.handlers.post_event = function(args)
	require_eval()
	local ev = ba.GameEvents[args.name]
	if not (ev and ev:isValid()) then
		H.raise("unknown game event " .. tostring(args.name), "names as in gamesequence.h")
	end
	-- by the event the name resolves to: the engine also takes lowercase names and numbers
	-- (gameseq_get_event_idx, ba.GameEvents; QA FR5-1)
	local which = ev.Name
	if H.EVENTS_THAT_END_THE_ENGINE[which] then
		H.raise(which .. " ends the engine from every state (game_process_event has no case for it)",
		        "it is listed by the engine but never handled")
	end
	-- Under SCPUI the debriefing's On State End override returns before the engine's
	-- debrief_close, so leaving it by a raw event keeps the lost attempt's stats in the pilot and
	-- a set Debrief_inited (a debug build asserts at the next debriefing). SCPUI's own buttons
	-- close it through ui.Debriefing (freespace.cpp game_leave_state; ctrlr_debrief.lua; ui.cpp
	-- replayMission). Issue #68 QA FR6-1.
	if (which == "GS_EVENT_START_GAME" or which == "GS_EVENT_END_GAME")
		and H.state_name() == "GS_STATE_DEBRIEF" and rawget(_G, "ScpuiSystem") ~= nil then
		H.raise(which .. " from SCPUI's debriefing skips its close",
		        "replay: lua 'ui.Debriefing.clearMissionStats() ui.Debriefing.replayMission(true)'; "
		        .. "accept: its own Accept button")
	end
	if which == "GS_EVENT_END_GAME" and not H.END_GAME_FROM[H.state_name()] then
		H.raise("GS_EVENT_END_GAME from " .. H.state_name() .. " would end the engine",
		        "post it from gameplay (resume a paused mission first) or the debriefing")
	end
	H.audit("post_event", which)                 -- the event it resolved to (QA FR6-5)
	H.flush_copies()      -- a raw event can end the engine: the disk copies first (issue #14 SL-1)
	return { posted = ba.postGameEvent(ev) }
end

-- ---- flying, autopilot and time (Task 12) --------------------------------------------------------
-- Lua flight input only reaches the ship while the control mode is FLIGHT_CONTROL_LUA_FULL, and
-- weapons are fired through the ship's firePrimary/fireSecondary/fireCountermeasure, because
-- continuous fire buttons are read from the keyboard (probe results section 6).

local function clamp(v, lo, hi)
	v = tonumber(v) or 0
	if v < lo then return lo end
	if v > hi then return hi end
	return v
end

H.piloting = false

local function restore_control()
	ba.setControlMode(FLIGHT_CONTROL_NORMAL)
	H.piloting = false
end

-- Apply one frame of flight input; returns the number of shots the fire calls reported.
local function apply_controls(args)
	local ci = ba.getControlInfo()
	ci.Pitch = clamp(args.pitch, -1, 1)
	ci.Heading = clamp(args.heading, -1, 1)
	ci.Bank = clamp(args.bank, -1, 1)
	ci.Forward = clamp(args.forward, -1, 1)
	local shots = 0
	if args.primary then shots = shots + (hv.Player:firePrimary() or 0) end
	if args.secondary then shots = shots + (hv.Player:fireSecondary() or 0) end
	if args.cm then hv.Player:fireCountermeasure() end
	return shots
end

-- The flight in progress, or nil: { seq = <the pilot command's seq>, stop = function(reason) }.
-- stop ends it, restores control and answers the pilot command. pilot_cancel uses it.
H.flight = nil

-- Backstop for a flight whose mission clock stops while the game still shows the flight screen
-- (pausing itself ends a flight, see flight_stop_reason): end after this many frames per second
-- of the caller's own wait. game.pilot waits seconds*10+10 wall seconds; 120 is
-- the engine's default frame cap (freespace.cpp Framerate_cap), so with that cap in place the
-- bound is reached no sooner than the caller's own timeout, and later at lower frame rates (one
-- probe under Xvfb measured about 16 fps). An engine running uncapped could reach it sooner.
H.PILOT_FPS_BOUND = 120

-- Why a flight that has not yet stopped should stop now, or nil to keep flying. "paused" covers
-- the pause screen, any other state over the flight, and dialog frames (QA finding SL2-4): mission
-- time stops there, so the flight would otherwise hold the controls until a cancel arrived, and
-- the pilot's input would resume, out of date, after the pause.
-- `collisions_at_start` is nil when the caller asked to keep flying through contacts.
local function flight_stop_reason(stop_at, ticks, max_ticks, collisions_at_start)
	if not mn.isInMission() then return "mission_end" end
	-- Death first: a ram that kills the player is reported as player_dead, not as a contact to
	-- steer away from (QA CR-11).
	if not H.player_ship() then return "player_dead" end
	-- A NEW contact during the flight hands control back at once, the way a pilot reacts, with
	-- the direction to what was hit in the reply. Contact that began before the flight (still
	-- grinding) does not count, so an escape flight can fly off (QA SLA-1). Before "time" so a
	-- contact on the last tick is still reported.
	if collisions_at_start and H.collisions_total > collisions_at_start then return "collision" end
	if mn.getMissionTime() >= stop_at then return "time" end
	if H.in_dialog or H.state_name() ~= "GS_STATE_GAME_PLAY" then return "paused" end
	if ticks > max_ticks then return "frame_limit" end
	return nil
end

H.handlers.pilot = function(args, seq)
	if not mn.isInMission() then
		H.raise("not in a mission (state " .. H.state_name() .. ")", "wait for GS_STATE_GAME_PLAY")
	end
	-- Paused: mission time stands still, so a flight would hold the controls until the caller
	-- gave up and then fly out-of-date input after the resume (QA finding SL-5). Under a popup the
	-- input would go to the ship beneath a modal dialog.
	if H.state_name() ~= "GS_STATE_GAME_PLAY" then
		H.raise("cannot fly while the game is paused or off the flight screen (state "
		        .. H.state_name() .. ")", "resume with `fsoctl time <id> --resume` first")
	end
	if H.in_dialog then
		H.raise("cannot fly while a dialog is up: " .. tostring(H.popup), "answer the popup first")
	end
	if H.piloting then H.raise("a pilot command is already running", "wait for it to finish") end
	if not H.player_ship() then
		H.raise("no player ship to fly", "the player may be dead or not yet arrived")
	end
	local seconds = clamp(args.seconds or 1, 0.05, 60)
	local stop_at = mn.getMissionTime() + seconds
	local max_ticks = math.ceil((seconds * 10 + 10) * H.PILOT_FPS_BOUND)
	local frames, shots, ticks, over = 0, 0, 0, false
	local start_total = H.collisions_total
	local collisions_at_start = args.stop_on_collision ~= false and start_total or nil
	ba.setControlMode(FLIGHT_CONTROL_LUA_FULL)
	H.piloting = true
	local function stop(reason)
		over = true
		H.flight = nil
		restore_control()
		H.reply(seq, true, { applied_frames = frames, shots = shots,
		                     mission_time = mn.getMissionTime(),
		                     completed = reason == "time", stopped_because = reason,
		                     -- Contacts started during the flight and the latest one, also
		                     -- when it kept flying through them (QA CR-5).
		                     collisions = H.collisions_total - start_total,
		                     collision = H.collisions_total > start_total and H.last_new_collision
		                                 or json.null,
		                     touching = H.touching() })
	end
	H.flight = { seq = seq, stop = stop }
	H.timers[#H.timers + 1] = {
		tick = function()
			if over then return true end           -- already stopped by pilot_cancel
			ticks = ticks + 1
			local reason = flight_stop_reason(stop_at, ticks, max_ticks, collisions_at_start)
			if reason then
				stop(reason)
				return true
			end
			shots = shots + apply_controls(args)
			frames = frames + 1
			return false
		end,
		-- A Lua error in a tick (QA findings SL-5 / CR-10): give the controls back, release the
		-- latch and tell the caller, instead of leaving LUA_FULL on for the rest of the session.
		on_error = function(err)
			over = true
			H.flight = nil
			restore_control()
			local msg = H.decode_error(err)
			H.reply(seq, false, "pilot stopped by a Lua error: " .. msg,
			        "control was handed back; see bridge_info last_error", "script_error")
		end,
	}
	return H.DEFERRED
end

-- Stop the flight started by pilot command `args.seq` (contract C4, ruling R5): control goes back
-- to the player, the latch is released and the flight's own reply says stopped_because
-- "cancelled". fsoctl sends this when a pilot call times out after the bridge took it (QA SL-5).
-- WHY the seq must match: a late cancel for a flight that already ended would otherwise stop the
-- next flight, started by someone else (QA finding Y-4).
H.handlers.pilot_cancel = function(args)
	if not (H.flight and H.flight.seq == tonumber(args.seq)) then
		return { cancelled = false, reason = "no matching flight" }
	end
	H.flight.stop("cancelled")
	return { cancelled = true }
end

-- Current flight control mode as the engine reports it ("NORMAL", "FULL", ... or ""), and the seq
-- of the pilot command flying, if any (what pilot_cancel needs).
H.handlers.control_mode = function()
	return { mode = ba.setControlMode(), flight_seq = H.flight and H.flight.seq or json.null }
end

-- applied is runSEXP's own answer (QA findings SF-14 / TA-6: the reply used to echo the request).
H.handlers.autopilot = function(args)
	if not mn.isInMission() then H.raise("not in a mission", "wait for GS_STATE_GAME_PLAY") end
	local applied
	if args.on then applied = mn.runSEXP("( player-use-ai )")
	else applied = mn.runSEXP("( player-not-use-ai )") end
	return { on = args.on == true, applied = applied == true }
end

-- Frames between a time change and its read-back reply.
H.TIME_READBACK_FRAMES = 3

-- What the game shows now. There is no Lua getter for time compression, so it is measured: this
-- frame's mission frame time over its real frame time, in percent. While paused that ratio means
-- nothing, so compression is null then.
local function time_readback(requested)
	local st = H.state_name()
	local comp = json.null
	local real = ba.getRealFrametime()
	if st == "GS_STATE_GAME_PLAY" and real > 0 then
		comp = math.floor(ba.getMissionFrametime() / real * 100 + 0.5)
	end
	return { compression = comp, requested_compression = requested,
	         paused = st == "GS_STATE_GAME_PAUSED", state = st }
end

H.handlers.time = function(args, seq)
	local st = H.state_name()
	if st ~= "GS_STATE_GAME_PLAY" and st ~= "GS_STATE_GAME_PAUSED" then
		H.raise("not in a mission (state " .. st .. ")", "wait for GS_STATE_GAME_PLAY")
	end
	if args.compression then
		-- set-time-compression also locks the player's compression keys; reset-time-compression
		-- returns to 1x and unlocks (sexps.html), so 100% uses the reset.
		if math.floor(args.compression) == 100 then
			mn.runSEXP("( reset-time-compression )")
		else
			mn.runSEXP("( set-time-compression " .. math.floor(args.compression) .. " )")
		end
	end
	if args.pause then
		if st ~= "GS_STATE_GAME_PLAY" then H.raise("already paused", "use resume") end
		ba.postGameEvent(ba.GameEvents["GS_EVENT_PAUSE_GAME"])
	end
	if args.resume then
		if st ~= "GS_STATE_GAME_PAUSED" then H.raise("not paused (state " .. st .. ")", "use pause") end
		ba.postGameEvent(ba.GameEvents["GS_EVENT_PREVIOUS_STATE"])
	end
	-- Reply a few frames later with what the game actually shows (QA finding SF-14): a posted
	-- pause or resume only takes effect when the engine processes the event on a later frame.
	local requested, waited = args.compression or json.null, 0
	H.timers[#H.timers + 1] = {
		tick = function()
			waited = waited + 1
			if waited <= H.TIME_READBACK_FRAMES then return false end
			H.reply(seq, true, time_readback(requested))
			return true
		end,
		on_error = function(err)
			H.reply(seq, false, "time read-back failed: " .. (H.decode_error(err)),
			        "the change itself was sent; check `fsoctl state`", "script_error")
		end,
	}
	return H.DEFERRED
end

-- ---- conditions for wait_for (Task 13) -----------------------------------------------------------
-- One evaluation per call: the bridge's own wait and advance call it every frame, an older
-- fsoctl polls it. Ship and event checks use this build's sexps:
-- is-event-true-delay / is-event-false-delay, is-destroyed-delay, has-departed-delay
-- (there is no is-departed-delay; probe results section 11).

local function goal_status(name)
	for i = 1, #mn.Goals do
		local g = mn.Goals[i]
		if g.Name == name then return H.goal_text(g) end
	end
	H.raise("no goal named " .. tostring(name), "list goals with `fsoctl state`")
end

local function check_in_mission(kind, v)
	if kind == "event_true" or kind == "event_false" then
		local st = H.event_status(v)
		return st == (kind == "event_true" and "true" or "false"), st
	end
	if kind == "destroyed" then
		-- fixed operator and a quoted name, as H.event_status: no gate (issue #32 QA CR-5)
		return mn.evaluateSEXP("( is-destroyed-delay 0 " .. quoted(H.require_ship(v)) .. " )"), v
	end
	if kind == "departed" then
		return mn.evaluateSEXP("( has-departed-delay 0 " .. quoted(H.require_ship(v)) .. " )"), v
	end
	if kind == "goal" then
		local name, want = string.match(tostring(v), "^(.-)=(%a+)$")
		if not name then H.raise("goal condition must be NAME=status", "e.g. Protect Iota=complete") end
		local st = goal_status(name)
		return st == want, st
	end
	H.raise("unknown wait kind " .. tostring(kind),
	        "state, mission_time, event_true, event_false, destroyed, departed, goal")
end

-- The `damage` wait: the first kept hit numbered above f.since whose target, attacker and lethal
-- flag match the filters that are set. Names compare without regard to case, like ship lookups.
-- Refused without the On Ship Damage hook: the hit counter never moves then, so the answer would
-- be "not met" for ever. WHY here and not where a condition is taken (H.claim_cond):
-- every damage condition is evaluated by this function, `wait` and `advance` evaluate theirs
-- once before they start anything, and `check` never went through the claim (QA FR9-3; #20).
function H.damage_check(f)
	local blind = H.damage_blind(mn.isInMission() and ba.getCurrentMPStatus() or nil)
	if blind then
		H.raise("a damage condition cannot be met here: " .. blind,
		        "see bridge_info for the hooks; damage is told only to a single-player session or "
		        .. "the player who runs a multiplayer game (mp MULTIPLAYER_MASTER in the mission "
		        .. "record); in a game a standalone server runs, that is the standalone, whose "
		        .. "log `events` reads once its session has stopped")
	end
	local since = tonumber(f.since) or 0
	local first = math.max(since + 1, H.hit_seq - H.HIT_KEEP + 1)
	for n = first, H.hit_seq do
		local h = H.hits[n]
		if h and (f.target == nil or string.lower(f.target) == string.lower(h.target))
			and (f.attacker == nil or (h.attacker ~= json.null
			                           and string.lower(f.attacker) == string.lower(h.attacker)))
			and (f.lethal == nil or f.lethal == h.lethal) then
			return { met = true, detail = { total = H.hit_seq, hit = h } }
		end
	end
	return { met = false, detail = { total = H.hit_seq, hit = json.null } }
end

-- The first kept hit numbered above `since` whose target is `name` (case ignored), or nil.
function H.first_hit_on(since, name)
	if name == nil then return nil end
	for n = math.max(since + 1, H.hit_seq - H.HIT_KEEP + 1), H.hit_seq do
		local h = H.hits[n]
		if h and string.lower(h.target) == string.lower(name) then return h end
	end
	return nil
end

H.handlers.check = function(args)
	local kind, v = args.kind, args.value
	if kind == "state" then return { met = H.state_name() == v, detail = H.state_name() } end
	if kind == "mission_time" then
		return { met = mn.getMissionTime() >= (tonumber(v) or 0), detail = mn.getMissionTime() }
	end
	if kind == "collision" then   -- met once the engine-run count passes the caller's baseline
		return { met = H.collisions_total > (tonumber(v) or 0),
		         detail = { total = H.collisions_total, last = H.last_new_collision or json.null,
		                    touching = H.touching(), errors = H.collision_errors,
		                    last_error = H.collision_last_error or json.null } }
	end
	if kind == "damage" then   -- met by the first hit after `since` that passes the filters
		return H.damage_check(type(v) == "table" and v or { since = tonumber(v) or 0 })
	end
	if not mn.isInMission() then return { met = false, detail = "not in mission: " .. H.state_name() } end
	local met, detail = check_in_mission(kind, v)
	return { met = met == true, detail = detail }
end

-- Warnings and errors the engine counted while loading the mod (validate, Task 18). Release builds
-- compile Warning() out, so there these counts stay 0.
H.handlers.counts = function()
	return { warnings = ui.PilotSelect.WarningCount, errors = ui.PilotSelect.ErrorCount }
end

-- Engine clocks for frame_stats' measuring window (contract C4, QA finding SF-10).
-- ba.getFrametimeOverall is documented as fix units, but the engine converts on the way out (it
-- pushes with the "x" format, which is f2fl: ade_args.h set_single_arg), so it is already seconds.
-- It is the running sum of the engine's per-frame Frametime (freespace.cpp game_set_frametime),
-- which is not wall time since start (one probe read 3.2 s a few seconds into a mission), so only
-- differences between two readings mean anything.
H.handlers.clock = function()
	local mt = json.null
	if mn.isInMission() then mt = mn.getMissionTime() end
	return { frametime_overall = ba.getFrametimeOverall(), mission_time = mt,
	         gameplay_frames = H.gameplay_frames }
end

-- ---- collision alerts and telemetry (2026-10-12, Dustin: "You should get an alert on collision
-- along with which direction the nearest object is so you can turn and fly away"; "make it
-- switchable, so the agent only turns it on for runs where it's necessary") ---------------------
-- Vector maths here reads .x/.y/.z only (no engine vector operators), so it means the same on an
-- engine vector and on the unit tier's plain tables.

-- Small vector helpers for plain {x, y, z} tables and engine vectors alike.
-- sub3(a, b): a - b. dot3(a, b): dot product. len3(a): length. r2(v): v rounded to 2 decimals.
local function sub3(a, b) return { x = a.x - b.x, y = a.y - b.y, z = a.z - b.z } end
local function dot3(a, b) return a.x * b.x + a.y * b.y + a.z * b.z end
local function len3(a) return math.sqrt(dot3(a, a)) end
local function r2(v) return math.floor(v * 100 + 0.5) / 100 end

-- World vector `w` in the player ship's own axes, as {right, up, forward}. With `unit` true the
-- result is normalised, and a zero vector gives nil: it has no direction, and {0,0,0} would read
-- as one (QA SF-5a).
local function ship_local(ship, w, unit)
	local o = ship.Orientation
	local x, y, z = dot3(w, o:getRvec()), dot3(w, o:getUvec()), dot3(w, o:getFvec())
	local n = 1
	if unit then
		n = math.sqrt(x * x + y * y + z * z)
		if n == 0 then return nil end
	end
	return { right = r2(x / n), up = r2(y / n), forward = r2(z / n) }
end

-- Run epoch: goes up each time a new run of a mission starts: its clock jumped back (a restart),
-- or another mission's name is seen after the old run ended (with no end hook in the build: the
-- name alone). Contacts and telemetry rows remember the epoch
-- they were recorded in, so after a restart `state` never shows the previous run's contact and
-- telemetry never mixes two timelines (QA SLA-3, SF-4). One detector serves both, so they cannot
-- disagree (QA Phase B). Called from the collision hook, every gameplay frame and each telemetry
-- command; repeat calls within one frame change nothing.
H.run_epoch = 0
H.run_mark = { mission = nil, t = -1 }   -- mission: the run's own name, set when it begins
H.run_start_frames = 0         -- H.gameplay_frames when the current run began

-- The mission's name as replies and records give it: inside a mission, the run's own (a campaign
-- names its next mission while the old one still runs, and the old run's contacts, trace, state
-- and summary must not carry the next one's name; QA XA-3, XK-2, XK-3); outside, the engine's.
function H.run_name()
	local R = H.run_mark
	-- not once the run has ended: then the engine's name is the next mission's (QA WP-2)
	return (mn.isInMission() and not R.ended and R.mission) or mn.getMissionFilename()
end

-- Gameplay frames since the current run began: what a frame-aligned replay waits for, so a
-- restart's earlier runs (whose frame counts differ between sessions) do not shift it (QA WP-6).
-- Never below 0: a run noticed off a counted frame starts at the next count (H.track_run), so
-- until that frame, and for good on a standalone, which counts no gameplay frames, the raw
-- difference is -1; "no frame of this run counted yet" is 0 (issue #31 QA CR-1/XFA-1/SL-2).
function H.run_frames() return math.max(0, H.gameplay_frames - H.run_start_frames) end
-- `on_frame`: called from a gameplay frame. R.ended (set at On Mission About To End, or by a
-- frame outside a mission) counts on its own only there: a restart made before the old run's clock passed the new run's first reading would
-- otherwise go unnoticed (QA SL-10), and the first gameplay frame after the end is always the new
-- run's, while a hook firing in between is not, so letting it count would bump the epoch twice.
-- WHY another name counts only once the old run has ended, where the build has the end hook
-- (issue #32, item 7): a campaign names the next mission while the old one still runs (a
-- red-alert handoff, "skip this mission", the death popup's "previous mission"; read from the
-- engine's source), and the old mission's last frames, deaths and goals were then filed under a
-- run that had not begun. "Ended" is the hook (every level close) or a frame outside a mission
-- (frame_body: a debriefing posted from the pause screen closes no level). The next run is then
-- counted on the new mission's first gameplay frame, or on its first hook if that comes first (a
-- standalone runs no gameplay frames, so there the name on a hook is what tells).
function H.track_run(on_frame)
	-- Still set from an earlier call: that one raised on the way. If a run had begun, its first records
	-- (the hook that called went on) and the fault stand before the "mission" record written now, where
	-- no reader of this run looks, so the fault is said again after it.
	local cut = H.noticing
	H.noticing = true
	local m, t = mn.getMissionFilename(), mn.getMissionTime()
	local R = H.run_mark
	local renamed = m ~= R.mission and (R.mission == nil or R.ended
		or H.hooks_status["On Mission About To End"] ~= "installed")
	if renamed or t < R.t - 0.001 or (R.ended and on_frame) then
		-- read before anything of the mark changes: were this to raise, the next call notices
		-- the run again (after the mark is used up nothing would, and the run would have no
		-- "mission" record)
		local mp = ba.getCurrentMPStatus()
		if R.mission ~= nil then H.run_epoch = H.run_epoch + 1 end
		-- frames are counted per run for holds (WP-6). Anything other than the frame's own count
		-- (a hook inside the simulation, the telemetry command, a state hook) notices a run before
		-- that run's first counted frame: on a counted frame the frame's own track_run(true)
		-- (frame_body, right after the count) has noticed it already. So such a run starts at the
		-- NEXT count, and its first frame reads 0 whichever side noticed it (issue #31 item 3).
		-- Keep frame_body's track_run(true) straight after the count, or this no longer holds.
		H.run_start_frames = on_frame and H.gameplay_frames or H.gameplay_frames + 1
		-- whoever notices the new run first (a hook on its first simulated frame, or the frame)
		-- uses up the mark, so the other cannot count the same run again (QA FR2-1)
		R.ended, R.mission, R.mp = false, m, mp
		H.contact_cur, H.contact_prev, H.contact_frame = {}, {}, nil
		-- The old run's open damage window and its end reason belong to it, not to this run:
		-- flushed before this run's marker, and the reason reset here, where the run begins, not
		-- at its first pass (a death on the first simulated frame sets it before any pass, and a
		-- standalone has no passes) (issue #32 QA SL-5/SL-10/CR-4).
		if H.flush_damage then H.flush_damage() end
		H.termination = nil
		H.faults = {}          -- not by run_epoch: the first run has the number the menus had
		-- The run's "mission" record is written here, where the run is noticed: a hook on its
		-- first simulated frame (a death, damage) runs before the once-a-second pass, and its
		-- record landed before the run's own marker, filed under the old run by a reader that
		-- splits the log at "mission" records (issue #32 item 9).
		-- hooks, mp and poll_events: what this session can record in this run, for whoever
		-- judges that a thing did NOT happen (`checks`, issue #83): each optional hook's status,
		-- this machine's part in the game (H.damage_blind) and whether event states are
		-- compared at all. The hooks are a copy: the record is what was so when the run began,
		-- whatever is written to the bridge's table later (nothing is, today).
		local hooks = setmetatable({}, { __jsontype = "object" })
		for name, status in pairs(H.hooks_status) do hooks[name] = status end
		-- A standalone compares no event states whatever its switch says: the comparing pass
		-- runs on gameplay frames, and a standalone runs none (issue #89, probe-results 32).
		local polled = H.switches.poll_events == true and H.switches.multi_role ~= "standalone"
		-- The part the engine says this machine plays must be the one the harness launched it
		-- for: a client that is the game's master is in a game of its own (issue #89: given
		-- -almission, every "standalone" match was run by its client), and a standalone that is
		-- not the master is not running the game. Said where the run is noticed, loudly.
		local role = H.switches.multi_role
		if (role == "client" and mp == "MULTIPLAYER_MASTER")
			or ((role == "standalone" or role == "host") and mp ~= "MULTIPLAYER_MASTER") then
			H.note_error("this session was launched as the match's " .. role .. " but the engine "
				.. "says it is " .. tostring(mp) .. ": it is not playing the part it was given")
		end
		H.log_event("mission", { mission = m, epoch = H.run_epoch,
		                         seed = H.switches.seed or json.null, hooks = hooks, mp = mp,
		                         poll_events = polled })
		if cut then
			H.record_fault("run", "looking for a new run failed just before this one was noticed: "
				.. "records of its first moments may stand before its start in the log")
		end
	end
	R.t = t
	if on_frame then R.ended = false end
	H.noticing = false
end

-- Contacts the player STARTED, counted over the whole engine run. WHY starts and not contact
-- frames: the engine re-tests an overlapping pair every frame with no cooldown
-- (collideshipship.cpp:1525/1541), so a ship grinding along a hull fires the hook every frame.
-- Counting every frame made `pilot` stop on the first frame of an escape that began while still
-- touching, trapping the agent on the hull (QA SLA-1 / CR-1). A contact counts when its object
-- touched nothing of ours in the previous simulation frame, or is a different object.
-- WHY never reset: a wait_for compares against the count it saw when it started, so a reset
-- would make that baseline stale (Architect audit).
H.collisions_total = 0
H.collision_errors = 0          -- collision-hook errors, shown in `state` and `check` (QA SF-3)
H.collision_last_error = nil
H.last_collision = nil          -- the latest contact frame's record, new contact or ongoing
H.last_new_collision = nil      -- the latest NEW contact (what pilot and check report)
H.COLLISION_SHOW_SEC = 5        -- `state` shows the last contact for this many mission seconds
-- Contact sets keyed by object: this simulation frame's (contact_cur, for H.gameplay_frames
-- value contact_frame) and the previous simulation frame's (contact_prev). WHY gameplay_frames
-- identifies a simulation frame: it goes up on each gameplay On Frame, which the engine runs
-- after each simulation (2d.cpp:3283-3289), and the hook runs inside the simulation (QA P3).
-- Not H.frames: that also counts paused and dialog frames, which have no simulation, so a pause
-- while touching would have turned the same contact into a new one (cross-family XFA-4).
H.contact_cur, H.contact_prev, H.contact_frame = {}, {}, nil

-- True while the player is in contact: the latest simulation frame had a contact. Read after a
-- gameplay frame, the last simulation stored gameplay_frames - 1 (the counter goes up after it).
function H.touching()
	return H.contact_frame ~= nil and H.contact_frame >= H.gameplay_frames - 1
end

-- Object hit by the player in this hook call: (valid ship or nil, kind, key for the contact sets).
-- Keys use getSignature, which ships, debris and asteroids all have (each handle type derives
-- from object: debris.cpp:16, asteroid.cpp:14, object.cpp:344), so two asteroids touched one
-- after the other are two contacts (cross-family XFA-1). Props are not here: their collision path
-- only asks this hook whether it overrides and never runs it (collideshipship.cpp:1664-1690,
-- XFA-2), and an override would change the collision itself.
local function contact_object(other)
	if other and other:isValid() then return other, "ship", "ship " .. tostring(other:getSignature()) end
	-- "unknown" is usually a ship destroyed in this very frame (handle no longer valid); two such
	-- in one frame share this key and count once, which is rare and bounded (XFK-8).
	local kind = (hv.Debris and "debris") or (hv.Asteroid and "asteroid") or "unknown"
	local obj = hv.Debris or hv.Asteroid
	if obj and obj:isValid() then return nil, kind, kind .. " " .. tostring(obj:getSignature()) end
	return nil, kind, kind
end

-- "On Ship Collision" handler (fsoharness-sct.tbm). Probe 2026-10-12 (session sd270dbee): the hook
-- also fires for every weapon hit on any ship (hv.Weapon set) and twice per ship-ship contact
-- (Ship and ShipB swapped), so only contacts that include the player and no weapon or beam count.
-- hv[...] of a variable this hook did not set is nil (hookvars.cpp indexer), so each read is
-- safe; hv.Ship and hv.ShipB are ship-typed, so their .Name exists.
local function on_ship_collision()
	if hv.Weapon ~= nil or hv.Beam ~= nil then return end
	local me = H.player_ship()          -- HitpointsMax below is ship-only (QA CR-2)
	if not me then return end
	local sig, a, b = me:getSignature(), hv.Ship, hv.ShipB
	local other
	if a and a:isValid() and a:getSignature() == sig then other = b
	elseif b and b:isValid() and b:getSignature() == sig then other = a
	else return end
	local f = H.gameplay_frames
	if H.contact_frame ~= f then
		H.contact_prev = (H.contact_frame == f - 1) and H.contact_cur or {}
		H.contact_cur, H.contact_frame = {}, f
	end
	local ship, kind, key = contact_object(other)
	if H.contact_cur[key] then return end          -- the swapped second call for this contact
	-- Every engine call site passes Hitpos (collideshipship.cpp:1421/1433, collidedebrisship.cpp
	-- :193/380); without one the direction is null rather than invented (QA CR-7, SF-5a).
	local point = hv.Hitpos
	local c = {
		frame = f, epoch = H.run_epoch, mission = H.run_name(),
		mission_time = r2(mn.getMissionTime()), other = ship and ship.Name or json.null,
		other_kind = kind,
		direction = (point and ship_local(me, sub3(point, me.Position), true)) or json.null,
		hull_pct = r2(me.HitpointsLeft * 100 / me.HitpointsMax),
		speed = r2(len3(me.Physics.Velocity)),
	}
	-- Everything is updated only after the record built, so an error building it changes no
	-- count and no dedupe set (QA SF-1); the swapped second call then tries again.
	H.contact_cur[key] = true
	c.new = not H.contact_prev[key]
	if c.new then H.collisions_total = H.collisions_total + 1 end
	c.count = H.collisions_total
	H.last_collision = c
	-- pilot and check report the contact that raised the count, not one still grinding beside it
	-- (cross-family XFK-3: grinding A while B hits would have named A).
	if c.new then
		H.last_new_collision = c
		H.log_event("collision", { other = c.other, other_kind = c.other_kind,
		                           direction = c.direction })
	end
end

-- Hook entry point: an error is counted and kept for `state` and `check`, never raised.
function H.ship_collision()
	-- a new run first, as every hook's guard does: a fault below then lands in the run it is of
	local ok, err = pcall(function() if mn.isInMission() then H.track_run() end end)
	if not ok then H.record_fault("run", err) end
	ok, err = pcall(on_ship_collision)
	if not ok then
		H.collision_errors = H.collision_errors + 1
		H.collision_last_error = H.record_fault("collision", err)
	end
end

-- The last contact if it belongs to this run of this mission and is at most COLLISION_SHOW_SEC
-- mission seconds old, else nil. Used by `state`.
function H.recent_collision()
	local c = H.last_collision
	if not c or c.epoch ~= H.run_epoch then return nil end   -- an epoch is one run of one mission
	-- mission_time is stored rounded to 0.01 s, so a contact from this very frame can read up to
	-- 0.005 s in the future (cross-family XFA-6).
	local age = mn.getMissionTime() - c.mission_time
	if age < -0.01 or age > H.COLLISION_SHOW_SEC then return nil end
	return c
end

-- Telemetry: while on, one row per gameplay frame into a ring of TELEM_CAP rows (125 s at the
-- engine's default 120 fps cap, freespace.cpp:370). Off by default; off costs one function call
-- and one table read per frame.
H.TELEM_CAP = 15000
H.TELEM_COLUMNS = { "t", "fwd_x", "fwd_y", "fwd_z", "rate_pitch", "rate_heading", "rate_bank",
                    "speed", "aim_err_deg", "target_dist", "hull_pct" }
H.telem = { on = false, buf = {}, head = 0, n = 0, epoch = 0, cleared = 0, error = nil }

-- Empty the ring and tie it to the current run.
local function telem_clear()
	local T = H.telem
	T.buf, T.head, T.n, T.epoch = {}, 0, 0, H.run_epoch
end

-- The i-th oldest row (1-based) of the ring.
local function telem_row(i)
	local T = H.telem
	return T.buf[((T.head - T.n + i - 1) % H.TELEM_CAP) + 1]
end

-- Aim error (degrees between the nose `f` and the target's centre) and target distance, or
-- -1, -1 without a target; 0, 0 if the target sits exactly at our position.
local function aim_of(me, f)
	local t = me.Target
	if not (t and t:isValid()) then return -1, -1 end
	local off = sub3(t.Position, me.Position)
	local d = len3(off)
	if d <= 0 then return 0, 0 end
	return math.deg(math.acos(math.max(-1, math.min(1, dot3(f, off) / d)))), d
end

-- Turn rate v as a share of its maximum m (0 when the ship cannot turn on that axis).
local function rate(v, m) return m > 0 and v / m or 0 end

-- Rows belong to one mission run: when a new run has started, empty the ring and say so in the
-- event log (QA SLA-4). Called before recording AND before every telemetry reply, so rows from an
-- earlier run are never returned beside the new run's clock, even while recording is off
-- (cross-family XFA-5).
local function telem_sync()
	local T = H.telem
	if T.epoch ~= H.run_epoch then
		if T.n > 0 then
			T.cleared = T.cleared + 1
			H.event("telemetry cleared: a new mission run started")
		end
		telem_clear()
	end
end

-- Append one row for the player ship (nothing while there is no player).
local function telem_record()
	local me = H.player_ship()          -- Target and HitpointsMax are ship-only (QA CR-1)
	if not me then return end
	telem_sync()
	local T, t = H.telem, mn.getMissionTime()
	local f = me.Orientation:getFvec()
	local rv, mx = me.Physics.RotationalVelocity, me.Physics.RotationalVelocityMax
	local aim, dist = aim_of(me, f)
	-- The whole row first, then cursor and count together: an error building it must leave the
	-- ring as it was (cross-family XFA-3).
	local row = { t, f.x, f.y, f.z, rate(rv.x, mx.x), rate(rv.y, mx.y), rate(rv.z, mx.z),
	              len3(me.Physics.Velocity), aim, dist, me.HitpointsLeft * 100 / me.HitpointsMax,
	              H.collisions_total }
	T.head = T.head % H.TELEM_CAP + 1
	T.buf[T.head] = row
	if T.n < H.TELEM_CAP then T.n = T.n + 1 end
end

-- Called from the frame body on normal gameplay frames. Its own pcall: an error here must not
-- stop the commands and timers that run after it in the frame, among them the `telemetry off`
-- that would end it (QA SF-2 / TA-5 / SLA-2). On an error telemetry switches itself off and
-- keeps the message for `telemetry read` / `off`.
function H.telemetry_frame()
	if not H.telem.on then return end
	local ok, err = pcall(telem_record)
	if not ok then
		H.telem.on = false
		H.telem.error = tostring(err)
		H.note_error(err)
		H.event("telemetry switched off by an error: " .. H.telem.error)
	end
end

-- Summary of rows[a..b]: aim error, share of frames within 3 degrees, wiggle (sign flips of a
-- turn rate above 5% of max, per second), peak turn rate, mean speed, contacts started in the
-- window. fps and wiggle need two rows spanning time; otherwise they are null (QA CR-3). Every
-- "per second" here is per MISSION second: under time compression the renderer's real frame
-- rate is fps x compression / 100 (cross-family XFA-7; frame_stats measures real frame times).
local function telem_summary(a, b)
	local first, last = telem_row(a), telem_row(b)
	local secs = last[1] - first[1]
	local aim_n, aim_sum, aim_min, aim_max, on3 = 0, 0, math.huge, -1, 0
	local flips, prev, peak, speed = { 0, 0, 0 }, { 0, 0, 0 }, 0, 0
	for i = a, b do
		local r = telem_row(i)
		if r[9] >= 0 then
			aim_n, aim_sum = aim_n + 1, aim_sum + r[9]
			aim_min, aim_max = math.min(aim_min, r[9]), math.max(aim_max, r[9])
			if r[9] <= 3 then on3 = on3 + 1 end
		end
		for k = 1, 3 do
			local w = r[4 + k]
			peak = math.max(peak, math.abs(w))
			if math.abs(w) > 0.05 then
				if prev[k] ~= 0 and (w > 0) ~= (prev[k] > 0) then flips[k] = flips[k] + 1 end
				prev[k] = w
			end
		end
		speed = speed + r[8]
	end
	local frames = b - a + 1
	local timed = frames >= 2 and secs >= 0.001
	return {
		frames = frames, seconds = r2(secs),
		fps = timed and r2((frames - 1) / secs) or json.null,
		aim_err_deg = aim_n > 0 and { mean = r2(aim_sum / aim_n), min = r2(aim_min),
		                              max = r2(aim_max), within_3deg_pct = r2(100 * on3 / aim_n) }
		              or json.null,
		wiggle_per_sec = timed and { pitch = r2(flips[1] / secs), heading = r2(flips[2] / secs),
		                             bank = r2(flips[3] / secs) } or json.null,
		peak_rate = r2(peak), mean_speed = r2(speed / frames),
		collisions = last[12] - first[12],
	}
end

-- State fields every telemetry reply carries: whether it is on, rows held, the mission clock
-- now, at the oldest row held (earlier ones were overwritten) and at the newest (a gap means
-- recording stopped, e.g. no player ship), how many
-- times a new run emptied it, and the error that switched it off (QA SF-4, SLA-4).
local function telem_status()
	local T = H.telem
	return { on = T.on, rows = T.n, now = r2(mn.getMissionTime()),
	         first_row_t = T.n > 0 and r2(telem_row(1)[1]) or json.null,
	         last_row_t = T.n > 0 and r2(telem_row(T.n)[1]) or json.null,
	         cleared = T.cleared, error = T.error or json.null }
end

-- Status plus rows of the last `seconds`, one per 1/hz seconds, as compact arrays under one
-- column list (aim and distance read -1 without a target).
local function telem_read(seconds, hz)
	local T, out = H.telem, telem_status()
	if T.n == 0 then return out end
	local from = telem_row(T.n)[1] - seconds
	local a = T.n
	while a > 1 and telem_row(a - 1)[1] >= from do a = a - 1 end
	local samples, next_t = {}, -math.huge
	for i = a, T.n do
		local r = telem_row(i)
		if r[1] >= next_t then
			local s = {}
			for k = 1, #H.TELEM_COLUMNS do s[k] = r2(r[k]) end
			samples[#samples + 1] = s
			next_t = r[1] + 1 / hz
		end
	end
	out.summary, out.columns, out.samples = telem_summary(a, T.n), H.TELEM_COLUMNS, samples
	return out
end

-- The kinds whose records are written by a hook at the moment the thing happens, so that `t` is that
-- moment. Of the others some are not: damage is summed over a mission second and written with the next hit,
-- goals and events are looked at once a second or less, and a state record of the next mission's
-- loading carries a clock that has begun again (issue #97 QA CR-1, CR-3, CR-4, TA-1).
H.TELEM_MOMENTS = { "collision", "death", "player_lethal_hit", "arrive", "depart", "subsystem",
                    "message", "hud" }

-- The event-log record `around` names: a record's number (`i`), or a kind, for the newest one.
-- Only this run's: the ring holds one run, and mission times start again with the next (the walk
-- goes back to the run's "mission" record, at most EVENT_CAP records).
local function telem_event(around)
	local L, n, moment = H.evlog, tonumber(around), {}
	for _, k in ipairs(H.TELEM_MOMENTS) do moment[k] = true end
	local kinds = "takes " .. table.concat(H.TELEM_MOMENTS, ", ")
	if not n and not moment[around] then
		H.raise("telemetry around " .. kinds .. "; not " .. tostring(around),
		        "only these records are sure to be written at the moment itself")
	end
	if n and n >= 1 and n < L.first then
		H.raise("event " .. n .. " is no longer kept", "the log keeps the last " .. H.EVENT_CAP)
	end
	for i = L.next - 1, L.first, -1 do
		local r = L.buf[i]
		if i == n and not moment[r.k] then
			H.raise("telemetry around " .. kinds .. "; record " .. i .. " is of kind " .. r.k,
			        "only those records are sure to be written at the moment itself")
		end
		if i == n or r.k == around then
			if type(r.t) ~= "number" then
				H.raise("record " .. i .. " has no mission time", "pick another")
			end
			return r
		end
		if r.k == "mission" then break end
	end
	H.raise("no event " .. tostring(around) .. " in the log for this mission run",
	        "in `events`, this run's records are the ones after the last `mission` record; its "
	        .. "not_recorded names the kinds this session cannot write, its bridge_faults what "
	        .. "failed in the bridge, and only the last "
	        .. H.EVENT_CAP .. " records are kept")
end

-- Status plus EVERY row within `seconds` of an event (issue #97: a ram lasts less than the 0.1 s
-- between the fastest samples of a plain read). At most TELEM_AROUND_ROWS, the ones nearest the
-- event in ring order; `rows_left_out` counts the rest. Times keep 4 decimals: rounded to 0.01 s
-- as in a plain read, neighbouring frames would share one.
H.TELEM_AROUND_ROWS = 400
local function telem_around(around, seconds)
	local ev, T, out = telem_event(around), H.telem, telem_status()
	out.event, out.columns, out.samples = ev, H.TELEM_COLUMNS, {}
	-- the window's first and last row, and the first at the event (or the one after: `t` in the
	-- log is rounded to a millisecond)
	local a, b, at = nil, nil, nil
	for i = T.n, 1, -1 do
		local t = telem_row(i)[1]
		if t < ev.t - seconds then break end
		if t <= ev.t + seconds then a, b = i, b or i end
		if t >= ev.t then at = i end
	end
	if not a then return out end
	at = math.min(at or b, b)
	local half = H.TELEM_AROUND_ROWS / 2
	local lo = math.max(a, math.min(at - half, b - 2 * half + 1))
	local hi = math.min(b, lo + 2 * half - 1)
	for i = lo, hi do
		local r, s = telem_row(i), {}
		for k = 1, #H.TELEM_COLUMNS do s[k] = r2(r[k]) end
		s[1] = math.floor(r[1] * 10000 + 0.5) / 10000
		out.samples[#out.samples + 1] = s
	end
	out.rows_left_out = (b - a) - (hi - lo)
	out.summary = telem_summary(lo, hi)
	return out
end

-- `telemetry` command: on (empties the ring, clears an old error), off, clear, read.
H.handlers.telemetry = function(args)
	if mn.isInMission() then H.track_run() end   -- notice a restart even with recording off
	telem_sync()
	local action = args.action
	if action == "on" then
		telem_clear()
		H.telem.on, H.telem.error = true, nil
		return telem_status()
	elseif action == "off" then
		H.telem.on = false
		return telem_status()
	elseif action == "clear" then
		telem_clear()
		return telem_status()
	elseif action == "read" and args.around ~= nil then
		return telem_around(args.around, clamp(args.seconds or 0.5, 0.01, 5))
	elseif action == "read" then
		return telem_read(clamp(args.seconds or 10, 0.1, 120), clamp(args.hz or 2, 0.1, 10))
	end
	H.raise("unknown telemetry action " .. tostring(action), "on, off, read or clear")
end

-- ---- startup stage switches (spec section 5); each one is off unless the harness set it -------

-- Each hook below records its switch's outcome in H.switch_status (heartbeat "switches"); a hook
-- that raises is retried and finally marked failed by run_pending_hooks.

H.on_state("GS_STATE_INITIAL_PLAYER_SELECT", function()
	if H.switches.pilot_mode ~= "create" then return end
	local name = H.switches.pilot_name or "HarnessPilot"
	-- Multiplayer roles need a multiplayer pilot: the main hall refuses the multiplayer door
	-- to a single-player one (probe-results 21.1: createPilot(name, true) works).
	local multi = H.switches.pilot_multi == true
	local created = ui.PilotSelect.createPilot(name, multi)
	H.event("createPilot " .. name .. " multi=" .. tostring(multi) .. " -> " .. tostring(created))
	if created ~= true then
		H.set_switch("pilot_mode", "failed: createPilot(" .. name .. ") returned " .. tostring(created))
		return
	end
	ui.PilotSelect.selectPilot(name, multi)
	H.set_switch("pilot_mode", "done")
end, "pilot_mode")

-- Clients: the main hall's multiplayer button posts GS_EVENT_MULTI_JOIN_GAME (mainhallmenu.cpp:
-- 387); nothing on the command line does, and -connect only acts once the join screen is up.
-- Posting the event is enough (probe-results 21.1).
H.on_state("GS_STATE_MAIN_MENU", function()
	if H.switches.multi_role ~= "client" then return end
	-- Once (QA CR-5): hooks run on every entry to a state, and the main hall is where a
	-- cancelled join returns, so a cancel (answer_popup) is final rather than retried forever.
	if H.switch_status.multi_join ~= "pending" then return end
	local ok = ba.postGameEvent(ba.GameEvents["GS_EVENT_MULTI_JOIN_GAME"])
	H.event("multi join -> " .. tostring(ok))
	H.set_switch("multi_join", ok and "done" or "failed: postGameEvent returned false")
end, "multi_join")

-- The first player to join a standalone becomes the host and lands on the "start game" screen
-- (game name, password, rank limits), which waits for Accept; Accept only posts
-- GS_EVENT_MULTI_HOST_SETUP (multiui.cpp:2662). Without this the client sat there for the whole
-- run (probe-results 21.2). Not a switch of its own: it is part of joining.
-- After the briefing, multiplayer goes back to the sync screen, where the HOST presses Launch;
-- Launch is multi_sync_start_countdown() (multiui.cpp:7887), exposed as ui.MultiSync.
-- startCountdown. The sync screen also appears BEFORE the briefing (mission load sync), where a
-- launch would be wrong, so it fires only once the briefing has been seen (engine test:
-- the client sat in GS_STATE_MULTI_MISSION_SYNC for 300 s before this hook existed).
-- Only the session the harness marked multi_launch (the one given --mission, the intended host)
-- presses it: a non-host client's call reaches the server too, and on a debug build trips a
-- live Assert (QA SL-3, XFA-2). The latch is cleared after it fires and whenever a mission's
-- flow restarts (host/client setup, debrief), so a second mission's pre-briefing sync does not
-- launch (QA SL-2, CR-4, TA-9).
-- A red-alert mission shows the red alert screen in place of the briefing and then returns to the
-- same sync screen (issue #63, test_multi_engine's red-alert host sat there for 300 s), so either
-- screen marks the briefing as seen.
H.multi_briefed = false
H.LAUNCH_READY_SEC = 60               -- real seconds on the sync screen before it says so

-- True when every player the game lists (this one included) is "Ready To Enter Mission", in the
-- engine's own words (its strings.tbl text, as the sync screen shows it); else false and why. A
-- proxy for the Launch button's own test, which skips this player and counts the standalone:
-- Lua's list leaves the standalone out, but this host turns ready only on the standalone's
-- player-settings packet, which the standalone sends from its sync screen (multimsgs.cpp).
-- A build without the player list (FSO before 2024-04-07) answers true: Launch is pressed at
-- once, as before this check existed.
function H.players_ready()
	local states = H.player_states()
	if not states then return true, "no player list" end
	local want = ba.XSTR("Ready To Enter Mission", 815, false)
	for _, state in ipairs(states) do
		if state ~= want then return false, "a player is " .. tostring(state) end
	end
	return #states > 0, "no player listed"
end

-- The state text of every player the game lists, this one included and a standalone left out
-- (net_player_h::isValid), then the same without the observers (the engine's own count of
-- players, multi_num_players, leaves the permanent ones out); nil on a build without the list (FSO before
-- 2024-04-07). State and Observer came with the handle itself (2024-04-02).
function H.player_states()
	if not (H.lib_has(ui, "MultiGeneral") and H.lib_has(ui.MultiGeneral, "NetPlayers")) then
		return nil
	end
	local states, pilots = {}, {}
	for i = 1, 32 do                  -- MAX_PLAYERS is 12 (pstypes.h); past it the handle is invalid
		local p = ui.MultiGeneral.NetPlayers[i]
		if p:isValid() then
			states[#states + 1] = p.State or ""
			if not p.Observer then pilots[#pilots + 1] = p.State or "" end
		end
	end
	return states, pilots
end

for _, briefed_state in ipairs({ "GS_STATE_BRIEFING", "GS_STATE_RED_ALERT" }) do
	H.on_state(briefed_state, function()
		if H.switches.multi_launch == true then H.multi_briefed = true end
	end)
end
for _, reset_state in ipairs({ "GS_STATE_MULTI_HOST_SETUP", "GS_STATE_MULTI_CLIENT_SETUP",
                               "GS_STATE_DEBRIEF" }) do
	H.on_state(reset_state, function() H.multi_briefed = false end)
end

H.on_state("GS_STATE_MULTI_MISSION_SYNC", function()
	if H.switches.multi_launch ~= true or not H.multi_briefed then return end
	H.multi_briefed = false
	-- Asked through H.lib_has (issue #63): an `and` guard reading ui.MultiSync would itself end the
	-- session on a build without it (FSO PR #6077, 2024-04). Without it the bridge says so and
	-- leaves Launch to the player.
	if not (H.lib_has(ui, "MultiSync") and H.lib_has(ui.MultiSync, "startCountdown")) then
		H.note_error("multi launch: this engine has no ui.MultiSync.startCountdown (FSO 2024-04); "
			.. "press Launch on the sync screen yourself")
		return
	end
	-- Only the game's host may press Launch (multiui.cpp asserts it): a mission-carrying session
	-- that joined after another player became host must leave it to that player (QA XFA-4).
	-- getCurrentMPStatus needs no check: it predates this build's startCountdown (3.8.0 vs 2024).
	local status = ba.getCurrentMPStatus()
	if status ~= "MULTIPLAYER_MASTER" and status ~= "MULTIPLAYER_HOST" then
		H.event("multi launch: not the game's host (" .. tostring(status) .. "); Launch left to it")
		return
	end
	-- Press when a player could: the screen shows Launch only once every player is "Ready To
	-- Enter Mission" (multiui.cpp, multi_netplayer_state_check(NETPLAYER_STATE_SETTINGS_ACK)).
	-- WHY wait (issue #89): a host that is not the master sends the press to the standalone, which
	-- drops it unless it is on its own sync screen (process_countdown_packet, multimsgs.cpp), and
	-- the host's press is latched, so a press sent first was lost for good (after a red alert's
	-- first-frame commit, four runs in five sat on the sync screen, 2026-12-21). Lua does not see
	-- the standalone in the player list, but this host turns ready only on the standalone's
	-- player-settings packet, which the standalone sends from that screen (multimsgs.cpp).
	-- After LAUNCH_READY_SEC with a player still not ready it says so loudly and keeps waiting,
	-- for as long as the screen is up. Pressed too early, a standalone drops the press and the
	-- latch makes that final; and a player host's countdown would pull a player who is still in
	-- the briefing into the mission without the exchange of loadouts, which waits for everyone
	-- (multi_sync_post_do, multiui.cpp). Only a game's master who is alone presses then: there is
	-- nobody else to wait for.
	local start, told = H.now_real(), false
	H.timers[#H.timers + 1] = {
		tick = function()
			if H.in_dialog then return false end
			if H.state_name() ~= "GS_STATE_MULTI_MISSION_SYNC" then
				H.event("multi launch: left the sync screen before every player was ready")
				return true
			end
			local ready, why = H.players_ready()
			if ready then
				ui.MultiSync.startCountdown()
				H.event("multi launch countdown started")
				return true
			end
			if told or H.now_real() - start < H.LAUNCH_READY_SEC then return false end
			if status == "MULTIPLAYER_MASTER" and #(H.player_states() or {}) < 2 then
				ui.MultiSync.startCountdown()
				H.note_error("multi launch: pressed without every player ready (" .. why .. ", "
					.. H.LAUNCH_READY_SEC .. " s)")
				return true
			end
			told = true
			H.note_error("multi launch: not pressed: a player was still not ready after "
				.. H.LAUNCH_READY_SEC .. " s (" .. why .. "); it is pressed once every player is")
			return false
		end,
	}
end)

H.on_state("GS_STATE_MULTI_START_GAME", function()
	if H.switches.multi_role ~= "client" then return end
	local ok = ba.postGameEvent(ba.GameEvents["GS_EVENT_MULTI_HOST_SETUP"])
	H.event("multi start-game accept -> " .. tostring(ok))
end, "multi_join")

-- Issue #89. The client that carries the match's mission joins the standalone plainly: given
-- -almission it would start a game of its own (cmdline.cpp sets Cmdline_start_netgame, which the
-- join screen checks before -connect), and the standalone would sit idle with nobody in it. The
-- standalone makes the first player the game's host (MULTIPLAYER_HOST here), who lands on host
-- setup; this does what that player would: pick the mission, then commit. What the engine does
-- underneath, each read in its source and the first two seen on the 2026-12-20 build:
--   * Such a host's mission list comes from the server in several packets (send_mission_items,
--     multimsgs.cpp; host setup asks for it on its first frame, where it read empty). Each
--     packet re-sorts the list and re-selects item 0 (multi_create_setup_list_data), which the
--     host then SENDS to the standalone (multi_create_list_set_item, multiui.cpp).
--   * The pick goes to the server, and the host's netgame names it only in the server's reply
--     (multiui.cpp writes it to a temporary netgame).
--   * The commit (closeMultiHostSetup(true), ui.cpp) commits the mission the NETGAME names, and
--     only if the engine's checks pass; a refusal is a popup and returns nothing to Lua. Between
--     FSO PR #6077 and #6096 (2024-04-02 to 04-17) its name comparison was inverted, so it
--     committed a mission that was NOT the netgame's.
--   * The commit is refused (a popup, "Please wait until all clients have finished joining")
--     while another player is still joining (multi_create_accept_hit), and once the game has
--     left forming no one else can join (multiutil.cpp, JOIN_DENY_JR_STATE).
-- So: pick when the wanted mission is listed; pick again (at most once a HOST_SETUP_REPICK_SEC)
-- while the netgame names another; commit only once the netgame names ours, the mission and
-- campaign lists have stopped growing for HOST_SETUP_SETTLE_SEC (a late packet, the campaign one
-- always last, would re-select item 0) and no listed player is joining; commit again every
-- HOST_RECOMMIT_SEC while host setup stays up; call it done
-- only when the game has left host setup for the sync screen with our mission still named. Never
-- on a dialog frame: a refusal's popup runs dialog frames while the commit is on the stack, and
-- acting there would commit again inside it. Every wait ends within HOST_SETUP_WAIT_SEC of the
-- bridge's real-time clock (the wait for players within HOST_PLAYERS_WAIT_SEC) and fails by
-- name, except while a popup is up (the heartbeat's
-- `popup` says which; with dismiss_popups it is answered at once). Once per session, like the
-- join (a second visit
-- to host setup is a player's own doing). The library names come from FSO PR #6077 (2024-04-02)
-- and a change of 2024-04-07 (ui.MultiGeneral), and are asked through H.lib_has first.
H.HOST_SETUP_WAIT_SEC = 60            -- for the list, the pick and the server's confirmation
H.HOST_SETUP_SETTLE_SEC = 2           -- both lists' lengths unchanged this long: none pending
H.HOST_SETUP_REPICK_SEC = 1           -- a pick the netgame does not name is sent again this often
H.HOST_COMMIT_WAIT_SEC = 20           -- for the commit to leave host setup
H.HOST_PLAYERS_WAIT_SEC = 300         -- for the players the launch waits for (each is a launch)
H.HOST_RECOMMIT_SEC = 2               -- a commit that left host setup up is made again this often
H.NET_MISSIONS_MAX = 4000             -- a bound on the mission list read (retail lists 84)
-- Each library before the names inside it: reading a member of a missing library is itself fatal.
local HOST_SETUP_NAMES = {
	{ function() return ui end, "MultiHostSetup", "ui" },
	{ function() return ui end, "MultiGeneral", "ui" },
	{ function() return ui.MultiHostSetup end, "NetMissions", "ui.MultiHostSetup" },
	{ function() return ui.MultiHostSetup end, "NetCampaigns", "ui.MultiHostSetup" },
	{ function() return ui.MultiHostSetup end, "closeMultiHostSetup", "ui.MultiHostSetup" },
	{ function() return ui.MultiGeneral end, "getNetGame", "ui.MultiGeneral" },
}

-- The mission list as the host sees it now: (the handle of the mission whose file name is
-- `want`, case ignored, or nil; how many missions are listed; whether the read stopped at
-- NET_MISSIONS_MAX with more to go).
local function net_mission_named(want)
	local list, lower, found = ui.MultiHostSetup.NetMissions, string.lower(want), nil
	for i = 1, H.NET_MISSIONS_MAX do
		local nm = list[i]
		if not nm:isValid() then return found, i - 1, false end
		if not found and string.lower(nm.Filename) == lower then found = nm end
	end
	return found, H.NET_MISSIONS_MAX, true
end

-- How many campaigns the host lists (the list the server sends last, after the missions).
local function net_campaign_count()
	local list = ui.MultiHostSetup.NetCampaigns
	for i = 1, H.NET_MISSIONS_MAX do
		if not list[i]:isValid() then return i - 1 end
	end
	return H.NET_MISSIONS_MAX
end

-- True when a player the game lists is still joining, in the engine's own words (its XSTR 806,
-- as the sync screens show it). The commit is refused until none is (multi_create_accept_hit).
local function a_player_is_joining()
	local joining = ba.XSTR("Joining", 806, false)
	for _, state in ipairs(H.player_states() or {}) do
		if state == joining then return true end
	end
	return false
end

-- Count the players in the game, say so when the number changed, and return whether as many are
-- in as the launch asked to wait for (switches.wait_for_players; issues #90, #108): observers do
-- not count, as in the engine. Once the mission is committed the game takes no one else until it
-- runs. Used only on a build with the player list (the hook below refuses the others by name).
local function count_players(P)
	local want = tonumber(H.switches.wait_for_players)
	if not want then return true end
	local _, pilots = H.player_states()
	local here = #pilots
	if here ~= P.players then
		P.players = here
		H.event("multi mission: " .. here .. " of " .. want .. " players are in")
	end
	return here >= want
end

-- The popups answered since `since` (the bridge's own log of them), for a failure message.
local function popups_since(since_frame)
	local seen = {}
	for _, line in ipairs(H.popups) do
		local ok, rec = pcall(json.decode, line)
		if ok and type(rec) == "table" and (rec.frame or 0) >= since_frame then
			seen[#seen + 1] = tostring(rec.text)
		end
	end
	return seen
end

local function host_setup_fail(why)
	H.set_switch("multi_mission", "failed: " .. why)
	return true
end

-- After the commit: done once the game reaches the sync screen with our mission still named.
-- While host setup stays up (a refusal: a player still joining when the commit was made, a
-- popup dismiss_popups answered), the commit is made again every HOST_RECOMMIT_SEC. A commit the
-- engine took but whose state change is slow is then sent twice; the standalone's second mission
-- sync posts a state it is already in, which the engine ignores (gamesequence.cpp), QA WP-3.
local function host_setup_committed(P, now)
	local state = H.state_name()
	if state == "GS_STATE_MULTI_HOST_SETUP" then
		if now - P.committed_at >= H.HOST_COMMIT_WAIT_SEC then
			local popups = popups_since(P.committed_frame)
			return host_setup_fail("the engine did not take the commit of " .. P.file .. ": host "
				.. "setup is still up after " .. H.HOST_COMMIT_WAIT_SEC .. " s and " .. P.commits
				.. " commits" .. (#popups > 0 and (" (popups since: " .. table.concat(popups, "; ")
				.. ")") or " (no popup: the engine's checks refused it silently)"))
		end
		if now - P.last_commit < H.HOST_RECOMMIT_SEC then return false end
		local full = count_players(P)
		if not full then
			-- One left while host setup is still up: wait again, bounded as before by confirmed_at.
			-- The commit was refused, or taken with the game not moved on yet (a standalone answers
			-- later); then the next tick finds host setup gone (P.commits).
			P.committed_at, P.full_at = nil, nil
			H.switch_status.multi_mission = "picking"
			H.event("multi mission: a player left after the commit; waiting again if it was refused")
		elseif not a_player_is_joining() then
			P.last_commit, P.commits = now, P.commits + 1
			ui.MultiHostSetup.closeMultiHostSetup(true)
			H.event("multi mission: committing " .. P.file .. " again (commit " .. P.commits .. ")")
		end
		return false
	end
	if not P.synced_at and state ~= "GS_STATE_MULTI_MISSION_SYNC" then
		return host_setup_fail("after the commit of " .. P.file .. " the game went to " .. state)
	end
	local named = ui.MultiGeneral.getNetGame().MissionFilename
	if string.lower(named) ~= string.lower(P.want) then
		return host_setup_fail("committed " .. P.file .. ", but the game is starting " .. named
			.. " (a list packet that came after the commit, or an engine whose commit compared "
			.. "names the wrong way round: FSO 2024-04-02 to 04-17)")
	end
	-- Done once the name has held for HOST_SETUP_SETTLE_SEC past the commit (QA WP-2): a list
	-- packet the host still handles re-selects item 0 and sends it, and the standalone applies a
	-- mission option in any state (multi_options.cpp), so the name is watched a little longer.
	-- The screens after the sync (the briefing, its own sync) all keep the netgame's name.
	P.synced_at = P.synced_at or now
	if now - P.synced_at < H.HOST_SETUP_SETTLE_SEC then return false end
	H.set_switch("multi_mission", "done")
	local full = count_players(P)
	if not full then                                -- one left as the commit was taken
		H.note_error("multi mission: the game started with " .. P.players .. " of the "
			.. H.switches.wait_for_players .. " players to wait for")
	end
	H.event("multi mission: " .. P.file .. " committed, and still named on " .. state)
	return true
end

-- One tick of the pick. Returns true when it has finished (done or failed).
local function host_setup_tick(P)
	if H.in_dialog then return false end
	local now = H.now_real()
	local on_setup = H.state_name() == "GS_STATE_MULTI_HOST_SETUP"
	if P.committed_at or (P.commits and not on_setup) then return host_setup_committed(P, now) end
	if not on_setup then
		return host_setup_fail("host setup closed before " .. P.want .. " was committed")
	end
	local nm, count, capped = net_mission_named(P.want)
	if capped then
		return host_setup_fail("the mission list is longer than the " .. H.NET_MISSIONS_MAX
			.. " entries read (NET_MISSIONS_MAX)")
	end
	local lengths = count .. "/" .. net_campaign_count()
	if lengths ~= P.lengths then P.lengths, P.count_at = lengths, now end
	local named = string.lower(ui.MultiGeneral.getNetGame().MissionFilename)
	local late = now - P.start >= H.HOST_SETUP_WAIT_SEC
	if not nm then
		if not late then return false end
		return host_setup_fail(count == 0 and ("the server sent no mission list in "
			.. H.HOST_SETUP_WAIT_SEC .. " s") or (P.want .. " is not among the " .. count
			.. " multiplayer missions this game lists"))
	end
	local players = tonumber(H.switches.wait_for_players)
	if players and players > nm.Players then        -- the engine would refuse the commit, once all
		return host_setup_fail(nm.Filename .. " takes at most " .. nm.Players .. " players, fewer "
			.. "than the " .. players .. " to wait for")    -- had joined (multi_create_ok_to_commit)
	end
	if named ~= string.lower(P.want) then
		if late then
			return host_setup_fail("the server did not confirm " .. nm.Filename .. " in "
				.. H.HOST_SETUP_WAIT_SEC .. " s (picked " .. P.picks .. " times)")
		end
		if P.picked_at and now - P.picked_at < H.HOST_SETUP_REPICK_SEC then return false end
		local ok = ui.MultiGeneral.getNetGame():setMission(nm)
		if ok ~= true then
			return host_setup_fail("setMission(" .. nm.Filename .. ") returned " .. tostring(ok))
		end
		P.picked_at, P.picks, P.file = now, P.picks + 1, nm.Filename
		H.event("multi mission: picked " .. P.file .. " of " .. count .. " listed (pick " .. P.picks
			.. "); waiting for the server to confirm it")
		return false
	end
	P.confirmed_at, P.start = P.confirmed_at or now, now    -- a pick lost later has its own wait
	local full = count_players(P)
	if not full then
		P.full_at = nil                         -- whoever comes instead gets the whole joining wait
		if now - P.confirmed_at < H.HOST_PLAYERS_WAIT_SEC then return false end
		-- a commit already sent may still be answered by a standalone: give it its time
		if P.commits and now - P.last_commit < H.HOST_COMMIT_WAIT_SEC then return false end
		return host_setup_fail("only " .. P.players .. " of " .. H.switches.wait_for_players
			.. " players are in after " .. H.HOST_PLAYERS_WAIT_SEC .. " s; " .. (P.commits
				and "an earlier commit was not taken" or "nothing was committed"))
	end
	P.full_at = P.full_at or now
	local settled, joining = now - P.count_at >= H.HOST_SETUP_SETTLE_SEC, a_player_is_joining()
	if not settled or joining then                  -- a packet may follow / it would be refused
		if now - P.full_at < H.HOST_SETUP_WAIT_SEC then return false end
		return host_setup_fail((joining and "a player was still joining" or "the mission lists "
			.. "kept changing") .. " " .. H.HOST_SETUP_WAIT_SEC .. " s after "
			.. (H.switches.wait_for_players and "enough players were in"
				or ("the server confirmed " .. nm.Filename)) .. "; nothing was committed")
	end
	P.file, P.committed_at, P.last_commit, P.commits = nm.Filename, now, now, 1
	P.committed_frame = H.frames
	H.switch_status.multi_mission = "committing"
	ui.MultiHostSetup.closeMultiHostSetup(true)
	H.event("multi mission: committing " .. P.file)
	return false
end

H.on_state("GS_STATE_MULTI_HOST_SETUP", function()
	local want = H.switches.multi_mission
	if type(want) ~= "string" or H.switch_status.multi_mission ~= "pending" then return end
	-- a client hosts a standalone's game (HOST); a player's own game is run by its host (MASTER)
	local part = H.switches.multi_role == "host" and "MULTIPLAYER_MASTER" or "MULTIPLAYER_HOST"
	if ba.getCurrentMPStatus() ~= part then
		H.set_switch("multi_mission", "failed: this session is on host setup but is not the "
			.. "game's host (" .. tostring(ba.getCurrentMPStatus()) .. ")")
		return
	end
	for _, n in ipairs(HOST_SETUP_NAMES) do
		if not H.lib_has(n[1](), n[2]) then
			H.set_switch("multi_mission", "failed: this engine has no " .. n[3] .. "." .. n[2]
				.. " (FSO 2024-04); pick the mission on host setup yourself")
			return
		end
	end
	if H.switches.wait_for_players and not H.player_states() then
		H.set_switch("multi_mission", "failed: this engine has no ui.MultiGeneral.NetPlayers (FSO "
			.. "2024-04), so the players cannot be counted; launch without --wait-for-players")
		return
	end
	H.switch_status.multi_mission = "picking"       -- once: a re-entry does not start a second
	local P = { want = want, start = H.now_real(), picks = 0, lengths = "", count_at = H.now_real() }
	H.timers[#H.timers + 1] = {
		tick = function() return host_setup_tick(P) end,
		on_error = function(err)
			H.set_switch("multi_mission", "failed: " .. (H.decode_error(err)))
		end,
	}
end, "multi_mission")

-- The carrier was not the first player in: another client became the host and picks the
-- mission, and this one lands on client setup, where nothing else would ever say so.
H.on_state("GS_STATE_MULTI_CLIENT_SETUP", function()
	if type(H.switches.multi_mission) ~= "string" then return end
	if H.switch_status.multi_mission ~= "pending" then return end
	H.set_switch("multi_mission", "failed: joined as a client: another player is the game's "
		.. "host and picks the mission (the session given --mission must be the first to join)")
end, "multi_mission")

-- The fiction viewer (a story text screen some missions show before the command briefing) waits
-- for Accept like the briefings (issue #60: an unattended launch with every skip sat there until
-- its wait timed out). skip_command_briefing takes the fiction viewer and the command briefing;
-- skip_briefing takes the briefing or the red alert screen. So skip_briefing alone leaves this
-- screen up, as it leaves the command briefing up. Alternative considered: its own skip_fiction
-- switch; rejected because every existing caller that asks for every skip would have to learn a
-- new name before its launches worked.
-- The event is the one the screen's own Accept button posts (fiction_viewer_exit in
-- missionui/fictionviewer.cpp): command briefing, else red alert, else briefing; the skips for
-- those screens then take over. ui.FictionViewer has no accept function, hence the copy.
-- The names the two skips read are asked first through H.lib_has (issue #63): a build without one
-- has the switch report it and the screen left up, where reading it was fatal. The fiction viewer
-- needs both, the command briefing only isRedAlertMission (QA FR-2).
local MN_SINCE = { hasCommandBriefing = "FSO PR #4584, 2022-08", isRedAlertMission = "2020-08" }
local function mn_names_or_fail(names)
	for _, name in ipairs(names) do
		if not H.lib_has(mn, name) then
			H.set_switch("skip_command_briefing", "failed: this engine has no mn." .. name ..
				" (" .. MN_SINCE[name] .. "); the screen is left up")
			return false
		end
	end
	return true
end

H.on_state("GS_STATE_FICTION_VIEWER", function()
	if not H.switches.skip_command_briefing then return end
	if not mn_names_or_fail({ "hasCommandBriefing", "isRedAlertMission" }) then return end
	local next_event = "GS_EVENT_START_BRIEFING"
	if mn.hasCommandBriefing() then next_event = "GS_EVENT_CMD_BRIEF"
	elseif mn.isRedAlertMission() then next_event = "GS_EVENT_RED_ALERT" end
	local ok = ba.postGameEvent(ba.GameEvents[next_event])
	H.event("skip fiction viewer: " .. next_event .. " -> " .. tostring(ok))
	if not ok then
		H.set_switch("skip_command_briefing", "failed: postGameEvent " .. next_event .. " returned false")
	elseif next_event ~= "GS_EVENT_CMD_BRIEF" then
		-- No command briefing follows, so this was the switch's whole job. With one, its own skip
		-- below reports the outcome.
		H.set_switch("skip_command_briefing", "done")
	end
end, "skip_command_briefing")

-- Like the fiction viewer's, this posts what the screen's own exit posts (cmd_brief_exit in
-- missionui/missioncmdbrief.cpp): the red alert screen for a red-alert mission, else the briefing
-- (QA CR-2; until 2026-12-16 it always posted the briefing, which the spec never said).
H.on_state("GS_STATE_CMD_BRIEF", function()
	if not H.switches.skip_command_briefing then return end
	if not mn_names_or_fail({ "isRedAlertMission" }) then return end
	local next_event = mn.isRedAlertMission() and "GS_EVENT_RED_ALERT" or "GS_EVENT_START_BRIEFING"
	local ok = ba.postGameEvent(ba.GameEvents[next_event])
	H.event("skip command briefing: " .. next_event .. " -> " .. tostring(ok))
	H.set_switch("skip_command_briefing",
		ok and "done" or ("failed: postGameEvent " .. next_event .. " returned false"))
end, "skip_command_briefing")

-- WHY a few frames before committing: the probe committed on the fifth briefing frame and that
-- worked; committing on the very first frame would act before the briefing screen has finished
-- setting up the loadout.
H.BRIEFING_COMMIT_FRAME = 5

-- Commit the loadout as the screen's own Commit/Continue does (ui.Briefing.commitToMission) and
-- record the result as skip_briefing's outcome; `what` names the screen in the bridge's event.
-- Used by the briefing and the multiplayer red alert skips (QA SL-6: one copy of the result
-- rules). A build without the function is reported, not fatal (issue #63, H.lib_has).
-- What commitToMission returns changed three times (fetched from the engine's history, QA FR-1):
-- from 5f183832e1 (2022-09-22) nothing; from a commit before 23.0 a number, 0 for success; from
-- 002783ce7c (2024-04-17, PR #6090) a COMMIT_* value, with COMMIT_SUCCESS a global from then on.
-- Each is read for what it is; nothing (nil) cannot say whether the commit went through, and is
-- reported as such rather than as success (it used to pass only because COMMIT_SUCCESS was nil too).
-- In multiplayer, only 002783ce7c onwards commits the multiplayer way (multi_ts_commit_pressed),
-- and COMMIT_SUCCESS came with it, so its absence there means an engine the skip cannot serve.
local function commit_and_report(what)
	if not (H.lib_has(ui, "Briefing") and H.lib_has(ui.Briefing, "commitToMission")) then
		H.set_switch("skip_briefing", "failed: this engine has no ui.Briefing.commitToMission "
			.. "(FSO 2022-09); the screen is left up")
		return
	end
	local success = rawget(_G, "COMMIT_SUCCESS")
	if H.in_multiplayer() and success == nil then
		H.set_switch("skip_briefing", "failed: this engine predates the multiplayer commit (FSO "
			.. "2024-04-17); the screen is left up")
		return
	end
	local r = ui.Briefing.commitToMission()
	H.event(what .. ": commitToMission -> " .. tostring(r))
	if r == nil then
		-- not "done": a failed commit on these builds opens the engine's validation popup and
		-- returns nothing too. Gameplay turns it into "done" (check_state_change).
		H.set_switch("skip_briefing", "unconfirmed: this engine's commitToMission returns no "
			.. "result; done once GS_STATE_GAME_PLAY is reached")
	elseif (success ~= nil and r == success) or r == 0 then
		H.set_switch("skip_briefing", "done")
	else
		H.set_switch("skip_briefing", "failed: commitToMission -> " .. tostring(r))
	end
end

-- The states (the engine's texts and string numbers, multiui.cpp) of a player whose machine has
-- set up its loadout data: every screen from the first one of a mission's briefing on.
local BRIEFED_STATES = { { "Briefing", 765 }, { "Ship Select", 809 }, { "Weapon Select", 810 },
	{ "Waiting", 811 }, { "Command Briefing", -1 }, { "Fiction Viewer", -1 }, { "Red Alert", -1 } }

-- True when every state in `states` is one of those; else false and the first that is not.
local function all_briefed(states)
	local known = {}
	for _, s in ipairs(BRIEFED_STATES) do known[ba.XSTR(s[1], s[2], false)] = true end
	for _, state in ipairs(states) do
		if not known[state] then return false, state end
	end
	return true
end

-- With more than one player the engine refuses every commit until the ships are locked, which
-- the game's host does with the Lock button (in team-versus-team, each team's captain does it
-- for the team): multi_ts_commit_pressed opens a popup and answers COMMIT_MULTI_PLAYERS_NO_SHIPS
-- (issue #108). Setting the netgame's Locked is that button (multi_ts_lock_pressed); from a player
-- who may not press it, it does nothing, so every session presses and waits until its own Locked
-- reads true, which for the others is the host's packet. A red alert needs no lock.
-- Never pressed before every player is on a briefing screen: a machine that gets the packet
-- earlier reads its loadout data through a null pointer and crashes (multi_ts_sync_interface;
-- reproduced 2026-12-21, probe-results section 32). A person takes seconds to press; this would
-- not. Each player's machine sends its state every 2 to 3 s (STATE_SEND_TIME, multi.cpp); an
-- observer's never does, so the last one seen for it is from before the briefing: with one in the
-- game Lock is pressed OBSERVER_GRACE_SEC after every player was there.
-- Returns whether a commit can be made. After BRIEFING_LOCK_SEC it says once, loudly, what it is
-- waiting for, and goes on for as long as the briefing is up, as the Launch press does: a commit
-- made without the lock is refused with a popup, and a person may be the one who locks.
-- `Locked` came with the COMMIT_* values (002783ce7c, 2024-04-17), hence the first check.
H.BRIEFING_LOCK_SEC = 120             -- for everyone to reach the briefing and the host to lock
H.OBSERVER_GRACE_SEC = 10
local function lock_ships(P)
	if not H.in_multiplayer() or rawget(_G, "COMMIT_SUCCESS") == nil then return true end
	local states, pilots = H.player_states()
	if not states or #pilots < 2 then return true end
	local net, now = ui.MultiGeneral.getNetGame(), H.now_real()
	if net.Locked then return true end
	if not P.start then
		P.start = now
		H.switch_status.skip_briefing = "pending"      -- not an earlier mission's "done"
		H.event("skip briefing: waiting for the ships to be locked (" .. #pilots .. " players)")
	end
	local briefed, state = all_briefed(pilots)
	P.briefed_at = briefed and (P.briefed_at or now) or nil
	local grace = #states > #pilots and H.OBSERVER_GRACE_SEC or 0
	local again = not P.pressed or now - P.pressed >= 1
	if briefed and again and now - P.briefed_at >= grace then
		P.pressed = now
		net.Locked = true
		if net.Locked then                          -- else it is not this player's to press
			H.event("skip briefing: locked the ships" .. (grace > 0 and (" (an observer is in the "
				.. "game: its screen is not known, so it was given " .. grace .. " s)") or ""))
			return true
		end
	end
	local waits = briefed and now - P.briefed_at < grace      -- only for the observer's time
	if not P.told and not waits and now - P.start >= H.BRIEFING_LOCK_SEC then
		P.told = true
		H.note_error("skip briefing: the ships are not locked after " .. H.BRIEFING_LOCK_SEC
			.. " s (" .. (briefed and "the game's host, or this team's captain, has not pressed Lock"
			or ("a player is " .. state)) .. "); committed once they are")
	end
	return false
end

H.on_state("GS_STATE_BRIEFING", function()
	if not H.switches.skip_briefing then return end
	local seen, lock = 0, {}
	H.timers[#H.timers + 1] = {
		tick = function()
			if H.state_name() ~= "GS_STATE_BRIEFING" then
				if lock.start and H.switch_status.skip_briefing == "pending" then
					H.set_switch("skip_briefing", "left before the ships were locked: another "
						.. "commit, or the game went elsewhere")
				end
				return true
			end
			-- Count only frames the briefing screen itself ran: on a dialog frame a popup is up over
			-- it, and committing then would act underneath the popup (QA finding CR-11).
			if H.in_dialog then return false end
			seen = seen + 1
			if seen < H.BRIEFING_COMMIT_FRAME then return false end
			local locked = lock_ships(lock)
			if locked then commit_and_report("skip briefing") end
			return locked
		end,
		on_error = function(err)
			H.set_switch("skip_briefing", "failed: " .. (H.decode_error(err)))
		end,
	}
end, "skip_briefing")

-- Red-alert missions show the red alert screen instead of the briefings. Its Continue button
-- (redalert.cpp red_alert_button_pressed) posts GS_EVENT_ENTER_GAME in single player and calls
-- multi_ts_commit_pressed() in multiplayer; ui.Briefing.commitToMission() makes that same call in
-- multiplayer (scripting/api/libs/ui.cpp), so a multiplayer session commits through it and reads
-- its COMMIT_* value, as the briefing skip does (issue #63: until then every machine posted
-- ENTER_GAME). A standalone never reaches this screen (it waits in GS_STATE_MULTI_STD_WAIT,
-- multiui.cpp). Unlike the briefing it commits on its first frame: the screen's loadout is set up
-- as the state is entered (common_select_init, red_alert_init in game_enter_state), not over its
-- first frames. H.in_multiplayer is the engine's own GM_MULTIPLAYER answer (QA CR-8, WP-2).
-- Exercised by tests/test_fiction_engine.py's
-- red-alert cells (single player) and tests/test_multi_engine.py's red-alert cells (multiplayer).
H.on_state("GS_STATE_RED_ALERT", function()
	if not H.switches.skip_briefing then return end
	if H.in_multiplayer() then
		commit_and_report("skip red alert screen")
		return
	end
	local ok = ba.postGameEvent(ba.GameEvents["GS_EVENT_ENTER_GAME"])
	H.event("skip red alert screen -> " .. tostring(ok))
	H.set_switch("skip_briefing", ok and "done" or "failed: postGameEvent returned false")
end, "skip_briefing")

-- ---- campaign play (issue #68) ------------------------------------------------------------------
-- A session launched with --campaign starts at the main hall with the harness's pilot. There the
-- bridge loads the campaign onto that pilot (player:loadCampaign, FSO 2021-03: the call the
-- campaign room makes; with a pilot copied from an earlier session it keeps that pilot's progress)
-- and posts GS_EVENT_NEW_CAMPAIGN, the event the ready room posts, which starts the campaign's
-- current mission (freespace.cpp: mission_load_up_campaign, then readyroom_continue_campaign).
-- loadCampaign's own GS_EVENT_MAIN_MENU does not flush the queued event: setting the state the
-- game is already in returns early (gamesequence.cpp). The skip switches then carry it through the
-- screens before the mission as for --mission.
-- Once per session: the main hall is also where a campaign's end and a lost mission return, and
-- starting the campaign again from there is the agent's choice, not the bridge's.
-- "done" only once a screen of the mission's start is reached: a start that shows a popup and
-- falls back to the main hall is not one (QA XFA-9). The main hall stays up when the file did not
-- load (NEW_CAMPAIGN then does nothing), and also, behind a popup, when the campaign is over or
-- has no missions (readyroom.cpp); the failure says all three (QA CR-5/SL-3/TA-7). Popup frames
-- are not counted, so a popup waiting for an answer does not use up the window.
H.CAMPAIGN_START_FRAMES = 300
-- A resumed pilot whose last mission offered a loop starts at the loop offer
-- (readyroom_continue_campaign posts GS_EVENT_LOOP_BRIEF from the main hall; QA FR-1).
local CAMPAIGN_STARTED = { GS_STATE_FICTION_VIEWER = true, GS_STATE_CMD_BRIEF = true,
                           GS_STATE_BRIEFING = true, GS_STATE_RED_ALERT = true,
                           GS_STATE_LOOP_BRIEF = true, GS_STATE_GAME_PLAY = true }
H.on_state("GS_STATE_MAIN_MENU", function()
	if H.switch_status.campaign ~= "pending" then return end
	local name = H.switches.campaign
	local player = ba.getCurrentPlayer()
	if not player:isValid() then
		H.set_switch("campaign", "failed: no valid player at the main hall")
		return
	end
	local loaded = player:loadCampaign(name)
	H.event("campaign: loadCampaign " .. name .. " -> " .. tostring(loaded))
	if loaded ~= true then
		H.set_switch("campaign", "failed: loadCampaign(" .. name .. ") returned " .. tostring(loaded))
		return
	end
	local posted = ba.postGameEvent(ba.GameEvents["GS_EVENT_NEW_CAMPAIGN"])
	if not posted then
		H.set_switch("campaign", "failed: postGameEvent GS_EVENT_NEW_CAMPAIGN returned false")
		return
	end
	H.set_switch("campaign", "starting")
	local frames, total = 0, 0
	H.timers[#H.timers + 1] = {
		tick = function()
			if CAMPAIGN_STARTED[H.state_name()] then
				H.set_switch("campaign", "done")
				return true
			end
			-- Backstop (Power of Ten rule 2, QA WP-8): a start parked off the main hall (an agent
			-- in the tech room first) would otherwise stay "starting". Only frames of such a
			-- screen count: the main hall has its own window below, and the mission load screen
			-- (GS_STATE_START_GAME) runs frames fast through a briefing cutscene, which must not
			-- fail a start that then succeeds; popup frames count nowhere (QA FR4-3).
			if not H.in_dialog and H.state_name() ~= "GS_STATE_MAIN_MENU"
				and H.state_name() ~= "GS_STATE_START_GAME" then
				total = total + 1
			end
			if total >= 50 * H.CAMPAIGN_START_FRAMES then
				H.set_switch("campaign", "failed: " .. name .. " reached no mission screen in " ..
					total .. " frames (the game left the main hall for something else)")
				return true
			end
			-- Only the main hall's own frames count: every failure leaves it up, and a mission
			-- load's screen (GS_STATE_START_GAME) runs On Frame many times while it loads, which
			-- must not use up the window on a slow build (QA FR-2).
			if H.in_dialog or H.state_name() ~= "GS_STATE_MAIN_MENU" then return false end
			frames = frames + 1
			if frames < H.CAMPAIGN_START_FRAMES then return false end
			H.set_switch("campaign", "failed: " .. name .. " did not start in " ..
				H.CAMPAIGN_START_FRAMES .. " frames: the engine could not load it (its name, or a " ..
				"mod missing), or the campaign is over or has no missions (bridge_info's popups " ..
				"and the engine log say which)")
			return true
		end,
		on_error = function(err) H.set_switch("campaign", "failed: " .. (H.decode_error(err))) end,
	}
end, "campaign")

-- Classes with a count above zero in a loadout pool, as { class name = count }. `pool` is
-- ui.ShipWepSelect.Ship_Pool or Weapon_Pool (FSO PR #4698, 2022-09), indexed by class number;
-- a class the mission does not offer reads -1 (ships) or 0 (weapons). The counts are what is
-- left in the pool after the loadout filled the player's wings (SM1-01, probed 2026-12-18: the
-- mission's +Weaponry Pool lists Rockeye 35, the briefing's pool held 15); on a replayed mission
-- that loadout is the previous attempt's (common_select_init keeps it, QA CR-11).
local function pool_counts(pool, classes)
	local out = setmetatable({}, { __jsontype = "object" })
	for i = 1, #classes do
		local n = pool[i]
		if n and n > 0 then out[classes[i].Name] = n end
	end
	return out
end

-- Names of the classes the campaign allows in loadouts: what its missions have unlocked so far
-- (Campaign.ships_allowed / weapons_allowed, which a mission's grants add to). AllowedInCampaign
-- (FSO 2023-08) is the engine's own answer, apart from what one mission's pool happens to hold
-- (QA XFA-1/XFN-2: a class unlocked but not stocked, or all of it equipped, is still listed).
local function allowed(classes)
	local out = {}
	for i = 1, #classes do
		if classes[i].AllowedInCampaign then out[#out + 1] = classes[i].Name end
	end
	return out
end

-- A mission name without its ".fs2", as mn.getMissionFilename gives the current one (the
-- campaign library's names keep the extension); json null for none.
local function bare(name)
	if name == nil then return json.null end
	return (string.gsub(name, "%.[Ff][Ss]2$", ""))
end

-- One "campaign" event record: the screen, the campaign, the mission and the one before it. On a
-- debriefing and a loop offer also `next`, the main branch Accept goes to (debrief_init evaluates
-- it; a loop offer can still replace it, QA CR-6/SL-6). Logged only while the game is in campaign
-- mode: a simulator mission started from the main hall later is no campaign handoff (QA CR-13).
local function log_campaign(screen, extra)
	if not mn.isInCampaign() then return end
	local rec = { screen = screen, campaign = ba.getCurrentPlayer():getCampaignFilename(),
	              mission = mn.getMissionFilename(), previous = bare(ca.getPrevMissionFilename()) }
	if screen == "debriefing" or screen == "loop_brief" then
		rec.next = bare(ca.getNextMissionFilename())
	end
	for k, v in pairs(extra or {}) do rec[k] = v end
	H.log_event("campaign", rec)
end

-- Screens a briefing or debriefing opens and returns from without a new handoff. Briefing: the
-- engine's own list of screens inside a briefing (freespace.cpp going_to_briefing_state: its
-- loadout screens are not closed for these), less the screens that come before a briefing.
-- Debriefing: the screens it pushes (game_enter_state). One record per handoff, not per entry
-- (QA CR-4/SL-5/XFN-9; HOTKEY_SCREEN, F3 from a briefing, QA FR-4).
local SAME_HANDOFF = {
	GS_STATE_BRIEFING = { GS_STATE_TEAM_SELECT = true, GS_STATE_SHIP_SELECT = true,
	                      GS_STATE_WEAPON_SELECT = true, GS_STATE_OPTIONS_MENU = true,
	                      GS_STATE_GAMEPLAY_HELP = true, GS_STATE_HOTKEY_SCREEN = true },
	GS_STATE_DEBRIEF = { GS_STATE_VIEW_MEDALS = true, GS_STATE_OPTIONS_MENU = true },
}

-- Debriefing, red alert and loop offer: logged on the screen's first frame, in the hook. A skip
-- can leave on that same frame (the red alert skip posts ENTER_GAME at once), and their data is
-- set when the state is entered (debrief_init, red_alert_init in game_enter_state), so waiting
-- would only lose the record (QA CR-1/SL-1/TA-2/XFA-3/XFN-1). A mission flagged for no
-- debriefing accepts inside debrief_do_frame before the frame is drawn, so the bridge never gets
-- a frame there and that mission leaves no debriefing record; the next briefing's `previous`
-- names it (QA FR-3). No pools there: a red-alert mission keeps the loadout the previous
-- one ended with and offers no choice (the engine sets its pools up all the same, QA SL-9).
for state, screen in pairs({ GS_STATE_DEBRIEF = "debriefing", GS_STATE_RED_ALERT = "red_alert",
                             GS_STATE_LOOP_BRIEF = "loop_brief" }) do
	H.on_state(state, function()
		if not H.switches.campaign then return end
		if SAME_HANDOFF[state] and SAME_HANDOFF[state][H.prev_state] then return end
		log_campaign(screen)
	end)
end

-- Briefing: logged on its CAMPAIGN_POOL_FRAME-th own frame (never a popup frame), with the pools
-- and what the campaign allows. The pools are read ONLY here: the engine sets them up as the
-- briefing state is entered (common_select_init; SCPUI's briefing sets the pointer up through
-- ui.Briefing.initBriefing but leaves the pools empty, see below) and clears them when the
-- loadout screens close (common_select_close), and Ship_Pool/Weapon_Pool read through that pointer without a
-- check (ui.cpp), so a read at any other moment ends the game. That is why the bridge reads them
-- and not the agent: with skip_briefing the briefing is gone before a `lua` command could land.
-- The read must come before skip_briefing commits (H.BRIEFING_COMMIT_FRAME; a Lua test pins the
-- order, QA SL-7), and a briefing left before its second frame is never read (QA TA-6).
H.CAMPAIGN_POOL_FRAME = 2
H.on_state("GS_STATE_BRIEFING", function()
	if not H.switches.campaign then return end
	if SAME_HANDOFF.GS_STATE_BRIEFING[H.prev_state] then return end
	local seen = 0
	H.timers[#H.timers + 1] = {
		tick = function()
			if H.state_name() ~= "GS_STATE_BRIEFING" then return true end
			if H.in_dialog then return false end
			seen = seen + 1
			if seen < H.CAMPAIGN_POOL_FRAME then return false end
			if not mn.isInCampaign() then return true end   -- a simulator mission: no record (WP-6)
			local rec = { allowed_ships = allowed(tb.ShipClasses),
			              allowed_weapons = allowed(tb.WeaponClasses) }
			if rawget(_G, "ScpuiSystem") ~= nil then
				-- SCPUI's briefing (MVPS 5) leaves the pools empty until its own loadout screen
				-- sets them up: read on SM1-01 for seconds into the briefing, 0 of every class
				-- (2026-12-18). An empty map would read as "nothing left", so they are left out.
				rec.ships, rec.weapons = json.null, json.null
				rec.pools_note = "not read: SCPUI is loaded, and its briefing sets the loadout pools "
					.. "up only in its loadout screen"
			else
				rec.ships = pool_counts(ui.ShipWepSelect.Ship_Pool, tb.ShipClasses)
				rec.weapons = pool_counts(ui.ShipWepSelect.Weapon_Pool, tb.WeaponClasses)
			end
			log_campaign("briefing", rec)
			return true
		end,
		-- no on_error: tick_timers notes the error itself (QA XFA-11)
	}
end)

-- ---- repeatability and observability (2026-12-05) -----------------------------------------------
-- Dustin's three asks for the harness: repeatable runs (seeded AI), cheap runs, and an agent that
-- can see what happened while it was thinking. Pieces, each its own command:
--   * claims and holds: every reply says when the bridge took the command (`at`: gameplay frame,
--     mission time); a command can be held until a frame or mission time (replay uses both).
--   * the event log: deaths, arrivals, departures, subsystems, messages, damage, goal and event
--     changes, contacts and state changes, each stamped with frame and mission time, read with
--     `events` from a cursor. Hooks come through engine.addHook, only for hook names the harness
--     found in this build (switches.hooks, fsoctl/features.py): addHook with an unknown name is a
--     LuaError, which ends a -noninteractive session.
--   * the damage ledger (On Ship Damage, FSO #7894): who hurt whom, with what.
--   * wait: a condition tested on every frame, answered on the first frame it holds.
--   * advance: run for N mission seconds or until a condition or an interrupt, then pause.
--   * sitrep: the player's situation in one small reply.
--   * the trace: a hash of every ship's state once per mission second, written to trace files,
--     so two runs can be compared for the first moment they differ (fsoctl diverge).
--   * summary: the run's outcome in the shape of FSO #7897's -sim_result file.

-- Mission time rounded to the millisecond (what every stamp carries), or nil if unreadable.
local function now_t()
	local ok, t = pcall(mn.getMissionTime)
	if ok and type(t) == "number" then return math.floor(t * 1000 + 0.5) / 1000 end
	return nil
end
H.now_t = now_t

-- Note when command `seq` was taken (see H.claims). `dialog`: taken on a popup frame, which
-- replay must hold for a popup frame, not a gameplay one (GAME_PLAY is still the state under a
-- popup).
function H.claim(seq)
	if H.claims_n >= H.CLAIMS_MAX then
		H.log_event("claims_reset", { live = H.claims_n })
		H.claims, H.claims_n = {}, 0
	end
	H.claims[seq] = { frame = H.gameplay_frames, run_frame = H.run_frames(), t = now_t() or json.null,
	                  state = H.state_name(), epoch = H.run_epoch, dialog = H.in_dialog == true }
	H.claims_n = H.claims_n + 1
end

function H.forget_claim(seq)
	if H.claims[seq] ~= nil then
		H.claims[seq] = nil
		H.claims_n = H.claims_n - 1
	end
end

-- True while command file `name` asks to be held: hold = {frame = N} runs it on the first
-- gameplay frame whose count is at least N, hold = {t = T} on the first gameplay frame at
-- mission time T or later; with epoch = E as well, not before the mission's run E (a restart
-- sets mission time back, so a time from a later run must not be met by an earlier one). A
-- command taken on a normal gameplay frame is released only on one (not a popup, not the pause
-- screen); one taken under a popup (hold.dialog, e.g. the answer to it) on a popup frame, or on
-- a gameplay frame once its own time has passed (the dialog flag of a key or click comes from a
-- heartbeat up to a second old, so a key pressed just after a popup closed can carry it; QA
-- FR1-7). A hold from a run this replay has already left (epoch below the current run) is
-- released at once, and logged: its moment is gone, and holding it would block every command
-- behind it. A hold older than its deadline_sec (its caller's own timeout plus slack: the caller
-- was killed without withdrawing it) is dropped with a refusal reply, so it cannot block the
-- channel for good (QA FR1-5). Returns true (hold), false (run it) or "dropped". A file that
-- cannot be read or decoded is not held: run_command then deals with it as before.
H.hold_seen = {}               -- command file -> H.now_real() when first seen held
function H.held(name)
	local text = read_all(name)
	local cmd = text and json.decode(text)
	if type(cmd) ~= "table" or type(cmd.hold) ~= "table" then return false end
	local f, t, e = tonumber(cmd.hold.frame), tonumber(cmd.hold.t), tonumber(cmd.hold.epoch)
	local rf = tonumber(cmd.hold.run_frame)    -- frame-aligned holds from a stamp with run_frame
	local now = H.now_real()
	H.hold_seen[name] = H.hold_seen[name] or now
	local dl = tonumber(cmd.hold.deadline_sec)
	if dl and now - H.hold_seen[name] > dl then
		-- claimed by rename first, as run_command does: if the file cannot be taken (busy, or
		-- withdrawn this instant) nothing is replied, so "nothing ran" is never said of a command
		-- that could still run (QA WP-10)
		local taken = name .. ".expired"
		cf.renameFile(name, taken, H.DIR)
		if not cf.fileExists(taken, H.DIR) then return true end
		cf.deleteFile(taken, H.DIR)
		H.hold_seen[name] = nil
		H.log_event("hold_expired", { seq = cmd.seq or json.null })
		if tonumber(cmd.seq) then
			H.reply(tonumber(cmd.seq), false, "held command expired in the bridge (its caller is gone)",
			        "nothing ran", "refused")
		end
		return "dropped"
	end
	if e and H.run_epoch > e then
		H.log_event("hold_released_late", { seq = cmd.seq or json.null, epoch = e,
		                                     run_epoch = H.run_epoch })
		H.hold_seen[name] = nil
		return false
	end
	local held = H.held_now(cmd.hold, f, t, e, rf)
	if not held then
		H.hold_seen[name] = nil
		if cmd.hold.dialog == true and not H.in_dialog then
			-- a dialog hold released by its time with no popup up: logged with its command, since
			-- the popup it answered may simply not have come yet in this run (QA FR3-3, FR4-2)
			H.log_event("hold_released_by_time", { seq = cmd.seq or json.null, hold_t = t or json.null })
		end
	end
	return held
end

-- The hold rule proper, for a command not expired and not from a past run.
function H.held_now(hold, f, t, e, rf)
	local frames_due = (rf and H.run_frames() < rf) or (f and H.gameplay_frames < f)
	if hold.dialog == true then
		if e and H.run_epoch < e then return true end
		if H.in_dialog then return false end
		-- no popup up: released once its own time or frame has passed (an approximate stamp's
		-- dialog flag can be a heartbeat old; QA FR1-7, and WP-7 for frame alignment)
		local gameplay = H.state_name() == "GS_STATE_GAME_PLAY"
		local past = gameplay and ((t and (now_t() or 0) >= t) or ((rf or f) and not frames_due))
		return not past                         -- a release by time is logged in H.held
	end
	if H.in_dialog or H.state_name() ~= "GS_STATE_GAME_PLAY" then return true end
	if e and H.run_epoch < e then return true end
	if frames_due then return true end
	if t and (now_t() or 0) < t then return true end
	return false
end

-- A held command that only syncs: replay sends one before a keyboard or mouse action, which
-- cannot itself be held in the engine, so the action follows within a few frames of its time.
H.handlers.sync = function() return { frame = H.gameplay_frames, t = now_t() or json.null } end

-- ---- event log ---------------------------------------------------------------------------------
H.EVENT_CAP = 20000            -- records kept; older ones are dropped (events reports `dropped`)
H.evlog = { buf = {}, first = 1, next = 1, counts = {} }   -- counts: records per kind, ever
H.watchers = {}                -- functions called with each new record (advance's interrupts)
-- A copy of every record on disk, so a run that crashes still leaves its events behind: chunk
-- files events-NNNN.txt in the channel folder, one JSON record per line, EVFILE_CHUNK per file
-- (more only while a write keeps failing), each rewritten whole about once a real second,
-- at each game state change and when it fills (append mode is unsafe), at most
-- EVFILE_MAX_CHUNKS files (then copying stops; `summary` says so in events_on_disk_full).
-- Fewer, larger files: every file here is stat'ed by the per-frame command listing (0.025 ms with
-- a few files, 0.95 ms with 2,440), while rewriting the current chunk once a second costs almost
-- nothing at any of these sizes (a 60-line trace chunk: 0.063 ms, a 20-line one 0.056 ms); all
-- measured on a 26.3 build (QA FR2-3, FR3-4). Smaller chunks were tried in QA and cost more.
H.EVFILE_CHUNK = 500
H.EVFILE_MAX_CHUNKS = 200
H.evfile = { lines = {}, chunk = 0, base = 0, dirty = false, full = false, written = 0 }

-- Append one record of `kind` with `fields`, stamped with its index i, gameplay frame f and
-- mission time t. Never raises: the log must not break the hook or frame that feeds it.
function H.log_event(kind, fields)
	local ok, err = pcall(function()
		local L = H.evlog
		local rec = fields or {}
		rec.i, rec.k, rec.f, rec.t = L.next, kind, H.gameplay_frames, now_t() or json.null
		L.buf[L.next] = rec
		L.next = L.next + 1
		L.counts[kind] = (L.counts[kind] or 0) + 1
		local E = H.evfile
		if not E.full then
			E.lines[#E.lines + 1] = json.encode(rec)
			E.dirty = true
			-- a full chunk goes to disk at once, so no chunk grows past EVFILE_CHUNK in a busy second;
			-- only when it becomes full, so a failing write is retried once a second, not per record
			-- and again at twice the size, where a write that keeps failing drops (issue #14 QA
			-- XFA-4: the paced write alone lets a busy real second grow it further)
			if #E.lines == H.EVFILE_CHUNK or #E.lines == 2 * H.EVFILE_CHUNK then H.flush_evfile() end
		end
		while L.next - L.first > H.EVENT_CAP do
			L.buf[L.first] = nil
			L.first = L.first + 1
		end
		for _, w in pairs(H.watchers) do w(rec) end
	end)
	if not ok then H.note_error(err) end
end

-- Name and kind of an object a hook handed us: a ship's name, or for a weapon or beam the name
-- of the ship that fired it and the weapon class. Hook objects arrive typed by breed
-- (ade_object_to_odata in ade.cpp), so .Name is read only after getBreedName() says "Ship".
-- Returns name (or nil), kind ("ship", "weapon", "beam", "asteroid", ... or nil), weapon class.
local function who(o)
	if o == nil then return nil end
	local ok, valid = pcall(function() return o:isValid() end)
	if not (ok and valid) then return nil end
	local breed = o:getBreedName()
	if breed == "Ship" then return o.Name, "ship", nil end
	if breed == "Weapon" or breed == "Beam" then
		local cls = try(function() return o.Class.Name end, nil)
		local parent
		if breed == "Beam" then parent = o.ParentShip else parent = o.Parent end
		local pname = nil
		if parent and parent:isValid() and parent:getBreedName() == "Ship" then pname = parent.Name end
		return pname, string.lower(breed), cls
	end
	return nil, string.lower(breed), nil
end
H.who = who

local function ship_name(o)
	if o and o:isValid() and o:getBreedName() == "Ship" then return o.Name end
	return nil
end

-- ---- damage ledger (On Ship Damage) -------------------------------------------------------------
-- One hit per hook call adds up fast (a beam hits every frame), so the log gets one "damage"
-- record per (target, attacker, kind, weapon) per mission second, and the ledger keeps the
-- totals for the current run of the mission.
H.dmg_window, H.dmg_window_sec = {}, nil
H.ledger, H.ledger_epoch = {}, nil
-- Every hit, numbered, for the `damage` wait: the log only gets per-second totals, and a wait on
-- those would fire up to a second late. The newest HIT_KEEP hits are kept.
H.HIT_KEEP = 256
H.hit_seq, H.hits = 0, {}

local function r1(v) return math.floor(v * 10 + 0.5) / 10 end

-- A window or ledger row as shown: sums are kept raw and rounded only here, because rounding a
-- running sum on every hit loses small per-frame damage (0.04 a frame rounds to nothing) and
-- makes totals depend on the frame rate.
local function shown(r, extra)
	local o = {}
	for k, v in pairs(r) do o[k] = v end
	o.hull, o.shield = r1(r.hull), r1(r.shield)
	for k, v in pairs(extra or {}) do o[k] = v end
	return o
end

-- Log the window's rows, each stamped with the mission second it sums (`sec`). Called when a
-- new second starts and at mission end; reads never call it (they show the open window instead),
-- so how often an agent reads does not change what the log holds.
local function flush_damage()
	for _, r in pairs(H.dmg_window) do H.log_event("damage", shown(r, { sec = H.dmg_window_sec })) end
	H.dmg_window = {}
end
H.flush_damage = flush_damage

-- The open window as provisional rows (not logged), for readers.
function H.open_damage()
	local out = {}
	for _, r in pairs(H.dmg_window) do
		out[#out + 1] = shown(r, { k = "damage", sec = H.dmg_window_sec, provisional = true })
	end
	return out
end

local function on_ship_damage()
	local target = ship_name(hv.Target)
	if not target then return end
	local attacker = select(1, who(hv.Attacker))
	local _, src_kind, weapon = who(hv.Source)
	local kind = hv.SourceKind or "OTHER"
	local hull, shield = tonumber(hv.HullDamage) or 0, tonumber(hv.ShieldDamage) or 0
	local lethal = hv.LethalHit == true
	local sec = math.floor(now_t() or 0)
	if H.dmg_window_sec ~= sec then flush_damage() H.dmg_window_sec = sec end
	local key = target .. "|" .. tostring(attacker) .. "|" .. kind .. "|" .. tostring(weapon)
	local w = H.dmg_window[key]
	if not w then
		w = { target = target, attacker = attacker or json.null, source = kind,
		      weapon = weapon or json.null, hull = 0, shield = 0, hits = 0, lethal = 0,
		      first_n = H.hit_seq + 1 }   -- the number its first hit gets below
		H.dmg_window[key] = w
	end
	w.hull, w.shield, w.hits = w.hull + hull, w.shield + shield, w.hits + 1
	if lethal then w.lethal = w.lethal + 1 end
	H.hit_seq = H.hit_seq + 1
	H.hits[H.hit_seq] = { n = H.hit_seq, target = target, attacker = attacker or json.null,
	                      source = kind, weapon = weapon or json.null, hull = r1(hull),
	                      shield = r1(shield), lethal = lethal, f = H.gameplay_frames,
	                      t = now_t() or json.null }
	H.hits[H.hit_seq - H.HIT_KEEP] = nil
	if H.ledger_epoch ~= H.run_epoch then H.ledger, H.ledger_epoch = {}, H.run_epoch end
	local row = H.ledger[key]
	if not row then
		row = { target = target, attacker = attacker or json.null, source = kind,
		        weapon = weapon or json.null, hull = 0, shield = 0, hits = 0, lethal = 0,
		        first_t = now_t() or json.null }
		H.ledger[key] = row
	end
	row.hull, row.shield, row.hits = row.hull + hull, row.shield + shield, row.hits + 1
	if lethal then row.lethal = row.lethal + 1 end
	row.last_t = now_t() or json.null
	-- Only the player's own hits are worth a record of their own; src_kind is kept for them.
	if lethal and target == ship_name(H.player_ship()) then
		H.log_event("player_lethal_hit", { attacker = attacker or json.null, source = kind,
		                                   weapon = weapon or json.null, via = src_kind })
	end
end

-- ---- the other hooks ---------------------------------------------------------------------------
H.termination = nil            -- why the mission ended (summary), from the hooks below
local function clip(text, n)
	text = tostring(text or "")
	if #text > n then return cut_text(text, n) .. "..." end
	return text
end

-- The engine reseeds its own generator from -seed at every mission load (game_level_init); this
-- does the same for Lua's math.random, after the load and before the mission's scripts start
-- (On Load Complete runs before On Mission Start), so a restarted or second mission draws the
-- same Lua numbers as a fresh launch. Not On Load Screen: a script there makes the engine flip
-- the load screen an extra time.
function H.reseed_lua()
	local seed = tonumber(H.switches.seed)
	if not seed then return end
	math.randomseed(seed)
	H.log_event("lua_seeded", { seed = seed })
end

H.HOOK_FNS = {
	["On Load Complete"] = H.reseed_lua,
	["On Ship Damage"] = on_ship_damage,
	["On Ship Death Started"] = function()
		local ship = ship_name(hv.Ship)
		if not ship then return end
		local killer, kind, weapon = who(hv.Killer)
		H.log_event("death", { ship = ship, killer = killer or json.null,
		                       killer_kind = kind or json.null, weapon = weapon or json.null })
		if ship == ship_name(H.player_ship()) then H.termination = H.termination or "player_died" end
	end,
	["On Ship Arrive"] = function()
		local ship = ship_name(hv.Ship)
		if ship then H.log_event("arrive", { ship = ship }) end
	end,
	["On Ship Depart"] = function()
		local ship = ship_name(hv.Ship)
		if ship then H.log_event("depart", { ship = ship, method = hv.Method or json.null }) end
	end,
	["On Subsystem Destroyed"] = function()
		local ship = ship_name(hv.Ship)
		local sub = hv.Subsystem
		local name = sub and sub:isValid() and try(function() return sub.Name end, nil)
		if ship then H.log_event("subsystem", { ship = ship, subsystem = name or json.null }) end
	end,
	["On Message Received"] = function()
		H.log_event("message", { name = hv.Name or json.null, sender = hv.SenderString or json.null,
		                         text = clip(hv.Message, 300), builtin = hv.Builtin == true })
	end,
	["On HUD Message Received"] = function()
		H.log_event("hud", { text = clip(hv.Text, 300) })
	end,
	-- This hook has no variables (global_hooks.cpp, Hook<>): where the game goes next shows in
	-- the "state" records that follow.
	["On Mission About To End"] = function()
		flush_damage()
		H.termination = H.termination or "mission_end"
		H.log_event("mission_end", {})
		H.run_mark.ended = true
		H.flush_copies()
	end,
	-- The engine runs this after a state's own closing code, so after a mission was stopped
	-- (unless another script overrides the hook: then nothing was closed, and no look is taken).
	["On State End"] = function() H.final_look() end,
	-- A standalone's goals (issue #89; H.STANDALONE_HOOKS). The engine evaluates goals on every
	-- simulated frame (missiongoals.cpp, GOAL_TIMESTAMP 0; twice a second in a training mission)
	-- and runs this when it finds one met or beyond reach, before it stores the status, so the
	-- record's time is the decision's, where a player's log can be a second late. Only goals
	-- still incomplete are evaluated, which is what `was` says. Not run for the goals left open
	-- that the engine fails in one go when a mission is over, or when a campaign's red alert
	-- hands over to the next one (mission_goal_fail_incomplete; a player's last look logs the
	-- second, see H.final_look). Two goals of one name are told apart by their order only.
	-- Written to disk at once: a standalone runs no frames, so no paced write, and until its
	-- mission ends nothing else saves what its hooks logged; a goal saves everything before it.
	["On Mission Goal Status Changed"] = function()
		H.log_event("goal", { name = hv.Name or json.null, was = "incomplete",
		                      status = hv.State == true and "complete" or "failed" })
		H.flush_copies()
	end,
}
-- Hooks only a standalone subscribes to (features.STANDALONE_HOOKS, held to it by a test): every
-- other session looks at its goals once a second (poll_changes) and would log each one twice.
H.STANDALONE_HOOKS = { ["On Mission Goal Status Changed"] = true }

-- hook name -> "installed" | "not in this build" | "not found in this build's file (...)" |
-- "not listed by the harness ..." | "failed: ..." (bridge_info shows it)
H.hooks_status = setmetatable({}, { __jsontype = "object" })

-- Subscribe to the optional hooks this build has (switches.hooks). A name missing from that list
-- is never passed to addHook (see the section comment). switches.hooks_from says where the
-- harness got the list: "reference", the engine's own list of its hooks (api_docs made the
-- build's reference), or a scan of the binary for the names, which misses a name that an
-- optimized build does not store as one string (measured: "On Message Received" in two GCC
-- release builds). So a name off a scanned list is "not found", not "not in this build". The
-- text names no remedy: what settles it is the build's reference, and whether making one is
-- safe depends on the session (api_docs runs a build outside the sandbox); the launch reply
-- says it for this session (launcher._hook_note).
function H.install_hooks()
	local have = {}
	for _, name in ipairs(type(H.switches.hooks) == "table" and H.switches.hooks or {}) do
		have[name] = true
	end
	local listed = type(H.switches.hooks) == "table"
	for name, fn in pairs(H.HOOK_FNS) do
		if H.STANDALONE_HOOKS[name] and H.switches.multi_role ~= "standalone" then
			-- not this session's: left out of hooks_status too, where it would read as missing
			-- (the table starts empty, so there is nothing to clear)
		elseif not have[name] then
			-- with no list, the bridge does not know what the build has: it says so
			H.hooks_status[name] = (not listed
					and "not listed by the harness (a build it could not scan, e.g. an AppImage)")
				or (H.switches.hooks_from == "reference" and "not in this build")
				or "not found in this build's file (a scan, which can miss a name)"
		-- the engine's `engine` library is userdata, not a table (probed on a 26.3 build); its
		-- addHook is asked for through H.lib_has, as reading a missing name is fatal (issue #63)
		elseif engine == nil or not H.lib_has(engine, "addHook") then
			H.hooks_status[name] = "failed: engine.addHook missing"
		else
			local guarded = function()
				-- a hook can fire before the frame that would notice a new run (damage on the
				-- first frame of a restart): look first, so its record lands in the right run
				if mn.isInMission() then
					local tok, terr = pcall(H.track_run)
					if not tok then H.record_fault("run", terr) end
				end
				local ok, err = pcall(fn)
				if not ok then H.record_fault(name, err) end
			end
			local ok, res = pcall(engine.addHook, name, guarded)
			H.hooks_status[name] = (ok and res) and "installed"
				or ("failed: " .. tostring(ok and "addHook returned false" or res))
		end
	end
end

-- ---- per-frame bookkeeping: goal and event changes, the trace -----------------------------------
H.POLL_EVERY_SEC = 1.0         -- goals and events are compared once per mission second
H.EVENT_POLL_MAX = 100         -- events compared in one pass after a run's first
H.SHARED_NAMES_MAX = 20        -- shared event names one events_unwatched record lists
-- event_at: the last event index compared; the next pass goes on from there and round again.
-- baselined: false until a run's first pass has looked at every event once.
-- final: true once the run's last look (H.final_look) was taken, or called off by a frame
-- outside the mission (frame_body).
H.poll_mark = { epoch = nil, goals = {}, events = {}, event_at = 0, baselined = false,
                final = false }

-- The name and status of event i, read under one pcall. It raises for a name that cannot go
-- into a sexp: empty, or holding " ! ( ) or a control character. That event is passed over.
-- looking_at keeps the name for the report when the status read is what raised.
local looking_at
local function event_look(i)
	looking_at = nil
	looking_at = mn.Events[i].Name
	return looking_at, H.event_status(looking_at)
end

-- A run's first pass, for one readable event: S.firsts keeps the name each key (the name with
-- ASCII case folded) was first seen under. A later event of a key already there is behind an
-- earlier one, and never read (the engine answers for the first of a name): it is counted, and
-- the name listed once, up to H.SHARED_NAMES_MAX (S.cut says a name found no room).
local function note_shared(S, key, name)
	local was = S.firsts[key]
	if was == nil then
		S.firsts[key] = name
		return
	end
	S.behind = S.behind + 1
	if was ~= true then
		if #S.names < H.SHARED_NAMES_MAX then
			S.names[#S.names + 1] = was
		else
			S.cut = true
		end
	end
	S.firsts[key] = true        -- dealt with: not listed again
end

-- `look`: nil for a pass, or the name of a whole look ("final_look": the run's last look,
-- H.final_look; "closing_look": the look before a stop, handlers.closing_look), which compares
-- every event like the first and marks its records with that name.
local function poll_changes(look)
	local P = H.poll_mark
	if P.epoch ~= H.run_epoch then
		P.epoch, P.goals, P.events, P.event_at, P.baselined = H.run_epoch, {}, {}, 0, false
		P.final = false
	end
	-- by index: two goals may share a name, and keyed by name they would flap every second.
	-- A first look compares against "incomplete", the status every goal has when a mission is
	-- loaded (the engine's mission_goal starts with satisfied = GOAL_INCOMPLETE), and marks the
	-- record first_look, as the event loop below does with "pending" (and with its caveat: a
	-- run that begins for the bridge with the mission under way logs what the look found).
	-- WHY not a baseline that logs nothing (as before): a goal already complete or failed by
	-- then was never in the log. Only a DECIDED goal is logged on a first look: "unknown"
	-- there is a status value the bridge does not recognise, not a change.
	for i = 1, #mn.Goals do
		local g = mn.Goals[i]
		local st = H.goal_text(g)
		local seen = P.goals[i]
		local was = seen or "incomplete"
		if was ~= st and (seen ~= nil or st == "complete" or st == "failed") then
			local rec = { name = g.Name, status = st, was = was, first_look = seen == nil or nil }
			if look then rec[look] = true end
			H.log_event("goal", rec)
		end
		P.goals[i] = st
	end
	-- Event states cost up to two sexp evaluations each, so they are compared only when the launch
	-- asked for it (switches.poll_events; fsoctl always does). A bridge booted without that
	-- switch (the unit tier) evaluates no sexp of its own.
	if H.switches.poll_events ~= true then return end
	-- A run's FIRST pass looks at every event; later passes compare EVENT_POLL_MAX of them,
	-- going round. A first look compares against "pending", the status every event has when a
	-- mission is loaded, so an event already decided by then is logged like a change. That
	-- record carries first_look = true, because "pending" there is the status a loaded mission
	-- starts from and not one this bridge saw. Should a run begin for the bridge with the
	-- mission under way (a client joining late would be one), the record is what the look
	-- found, at the look's time. WHY not treat the first look as a baseline that logs nothing
	-- (as before): retail SM1-01 has two events decided before the first look, and they were
	-- never in the log. WHY a whole first pass:
	-- those are then logged at the run's first frame and not up to N / EVENT_POLL_MAX passes
	-- later, and the notice below needs one look at everything. WHY going round and not only
	-- the first EVENT_POLL_MAX (as once): the later events were never compared at all. What
	-- the bound costs: a change is logged up to ceil(N / EVENT_POLL_MAX) PASSES after it
	-- happened (a pass is one mission second that a frame lands in) and carries the time it
	-- was seen; a status that flips and flips back between two looks is not logged, and a
	-- change after the run's last pass is logged only by H.final_look. Status is asked by
	-- NAME, and the engine's lookup ignores case: of events sharing a name it answers for the
	-- first, so the statuses are kept by the lowercased name (kept by the name as written,
	-- "Wave" and "wave" logged the one change twice). A pass over every event (a run's first,
	-- and its final look) costs two lookups and up to two sexp evaluations per event, each a
	-- scan of the event list: the first was measured on FSO 26.3 at 0.03 s for 1,000 events
	-- and 0.8 s for 5,000 (1.6 s in a debug build).
	local total = #mn.Events
	local first = not P.baselined
	local span = (first or look) and total or math.min(total, H.EVENT_POLL_MAX)
	local i, unread, who, why = P.event_at, 0, nil, nil
	local S = first and { firsts = {}, behind = 0, names = {}, cut = false } or nil
	for _ = 1, span do
		i = i % total + 1
		local ok, name, st = pcall(event_look, i)
		if ok then
			local key = string.lower(name)
			if S then note_shared(S, key, name) end
			local seen = P.events[key]
			local was = seen or "pending"
			if was ~= st then
				-- first_look: true only on a record made by an event's first look in a run
				local rec = { name = name, status = st, was = was, first_look = seen == nil or nil }
				if look then rec[look] = true end
				H.log_event("event", rec)
			end
			P.events[key] = st
		elseif select(3, H.decode_error(name)) ~= "refused" then
			H.record_fault("look", name)        -- not a name that cannot be read, which is refused
		elseif first then
			unread = unread + 1
			if unread == 1 then who, why = looking_at, (H.decode_error(name)) end
		end
	end
	-- Said once per run, as a record in the event log like the bridge's other notices: the
	-- events that cannot be read are not watched. WHY not the error count: such names are
	-- ordinary in mods (a parenthesis in an event's name), and the count and its one
	-- last-error slot are for the bridge's own faults.
	if unread > 0 then
		H.log_event("events_unwatched", { count = unread, name = who or json.null, reason = why })
	end
	-- The same notice for events behind an earlier one of their name (retail SM1-01 has two
	-- such names): `names` lists each shared name once, as its first event spells it, so a
	-- reader can tell which names an absence says nothing about (`checks`, issue #83); `more`
	-- (true or absent) says the mission has more shared names than the list holds.
	if S and S.behind > 0 then
		H.log_event("events_unwatched", { count = S.behind, name = S.names[1] or json.null,
			names = S.names, more = S.cut or nil, reason = "shares its name with an earlier "
				.. "event (the engine answers for the first of a name, whatever its case)" })
	end
	P.event_at, P.baselined = i, true
end

-- A run's LAST look: goals and every event, compared once more when the mission has been
-- stopped. WHY: passes run on gameplay frames, once a mission second, so a change after the
-- last pass was never compared: the last second (in a mission of more than EVENT_POLL_MAX
-- events, the last few), and everything from the player's death on, since the death states
-- are not gameplay frames. The usual victim was the event that ends the mission. WHY from On
-- State End and not from On Mission About To End: there the engine is still in the mission,
-- where the -delay event sexps this bridge asks (H.event_status) answer "not yet" for an event
-- that fired on the current frame, as an
-- end-mission event has (probed on FSO 26.3: such an event read pending at About To End and
-- true at On State End). WHY not on the next frame: by then a debriefing has failed every
-- incomplete goal and marked every event not yet done false, a fired repeating one included
-- (the probe saw the never-fired case; missiongoals.cpp the rest), which are not changes of
-- the run. So: only after a level was closed (run_mark.ended), only with the mission stopped
-- (the condition the probe measured; a level close does not always stop the mission, as a
-- failed load and a standalone's reset call it bare, but no path was found that reaches On
-- State End with the mission on, so this keeps the look to what was measured), only for a run whose first pass began (P.epoch is
-- the run's from then on; a first pass that raised part-way makes this look the first), and
-- once (P.final): a later state end in the same debriefing would log those rewrites.
-- frame_body sets P.final on any frame outside a mission, for a run that was left without a
-- level close.
-- What it cannot tell apart: a campaign's red-alert handoff fails what is open, and its "skip
-- this mission" marks everything complete, BEFORE the mission is stopped (redalert.cpp,
-- missioncampaign.cpp; read, not run). A look taken on such an end logs that closeout as
-- changes, and that is wanted (owner, 2026-12-14, issue #32 item 10: "log"). Its records carry
-- final_look = true for that reason and because their time is the look's: they follow the
-- run's mission_end record and carry the mission's last clock reading. (Before item 7 was
-- fixed, a handoff that named the next mission first counted as a new run and got no look.)
function H.final_look()
	local P = H.poll_mark
	if P.final or P.epoch ~= H.run_epoch then return end
	if not H.run_mark.ended or mn.isInMission() then return end
	P.final = true
	local ok, err = pcall(poll_changes, "final_look")
	if not ok then H.record_fault("look", err) end
	-- Its own record, after the changes it found and only when it ran whole: a reader can then
	-- tell a mission that ended without this look (no On State End hook, an engine that died
	-- right after the end), where a goal or event decided in the last second is not in the log
	-- (`checks`, issue #83).
	if ok then H.log_event("final_look", {}) end
	H.flush_copies()     -- now: another screen loads next, and a crash there must not lose these
end

-- Trace: one checkpoint per mission second; a checkpoint hashes every ship's position (0.1 m),
-- hull and shields (0.1) and the goal states. Two runs with equal checkpoints were in the same
-- state at that second, to that rounding. Checkpoints are written to trace-NNNN.txt files, one
-- JSON object per line, TRACE_CHUNK per file, each file rewritten whole (append mode is unsafe),
-- at most TRACE_MAX_CHUNKS files (then tracing stops and says so in `trace_status`).
H.TRACE_EVERY_SEC = 1.0
-- 60 per file, 240 files (four hours of checkpoints): see H.EVFILE_CHUNK for why fewer, larger
-- files. observe.TRACE_FILES must match H.TRACE_MAX_CHUNKS.
H.TRACE_CHUNK = 60
H.TRACE_MAX_CHUNKS = 240
-- How often, in real seconds, the current trace and events chunks are written to disk (issue
-- #14). Each write rewrites the whole chunk, and records come once per MISSION second, so under
-- time compression (64x: 64 a real second) a write per record cost the frame thread that many
-- whole-chunk rewrites a real second. Writes are paced by the real clock instead (paced_write): at
-- most about one a real second, at once when a chunk fills, and when a mission ends, a stop
-- looks, or the game state changes. A crash loses at most about this much real time of the disk
-- copy, which under time compression is that many times more mission time (64 checkpoints at
-- 64x). Measured on retail sm1-01 at 64x, 10 real seconds: trace rewrites 610 -> 12, events
-- rewrites 72 -> 9.
H.WRITE_EVERY_REAL_SEC = 1.0
-- n: checkpoints taken (always the finished chunks' lines plus #lines); saved_n: lines of the
-- current chunk on disk. Unless saved, #lines - saved_n wait for the paced write (issue #14).
H.trace = { n = 0, lines = {}, chunk = 0, last_k = nil, last_epoch = nil, full = false, saved = false,
            last = nil }

-- Write the current trace chunk if it holds checkpoints not yet on disk (issue #14: paced_write
-- calls this about once a real second; a full chunk, mission end, a closing look and a state
-- change call it at once). Returns whether every checkpoint taken is on disk.
function H.flush_trace()
	local T = H.trace
	if T.saved or #T.lines == 0 then return true end
	T.saved = write_atomic(string.format("trace-%04d.txt", T.chunk), table.concat(T.lines, "\n") .. "\n")
	if T.saved then T.saved_n = #T.lines end      -- lines of this chunk on disk
	return T.saved
end

-- 64-bit-ish string hash from two 32-bit lanes, in plain arithmetic (no bit library: doubles
-- hold every intermediate exactly, the largest is under 2^38).
local function hash(text)
	local a, b = 5381, 52711
	for i = 1, #text do
		local c = string.byte(text, i)
		a = (a * 33 + c) % 4294967296
		b = (b * 31 + c) % 4294967291
	end
	return string.format("%08x%08x", a, b)
end
H.hash = hash

local function fmt1(v) return string.format("%.1f", tonumber(v) or 0) end

function H.checkpoint(k)
	local per, names = {}, {}
	for i = 1, #mn.Ships do
		local sh = mn.Ships[i]
		local name = sh.Name
		local p = sh.Position
		local line = table.concat({ fmt1(p.x), fmt1(p.y), fmt1(p.z),
			fmt1(try(function() return sh.HitpointsLeft end, 0)),
			fmt1(try(function() return sh.Shields.CombinedLeft end, 0)) }, "|")
		per[name] = hash(line)
		names[#names + 1] = name
	end
	table.sort(names)
	local parts = {}
	for _, n in ipairs(names) do parts[#parts + 1] = n .. "=" .. per[n] end
	for i = 1, #mn.Goals do parts[#parts + 1] = mn.Goals[i].Name .. "=" .. H.goal_text(mn.Goals[i]) end
	return { k = k, t = now_t() or json.null, f = H.gameplay_frames, epoch = H.run_epoch,
	         mission = H.run_name(), n = #names, h = hash(table.concat(parts, ";")),
	         ships = per }
end

local function trace_frame()
	local T = H.trace
	if T.full then return end
	local k = math.floor((now_t() or 0) / H.TRACE_EVERY_SEC)
	if T.last_epoch == H.run_epoch and T.last_k ~= nil and k <= T.last_k then return end
	local cp = H.checkpoint(k)
	T.last_k, T.last_epoch, T.last = k, H.run_epoch, { k = cp.k, t = cp.t, h = cp.h, n = cp.n }
	-- a full chunk is left behind only once it is on disk; a failed write is retried next second,
	-- and at twice the chunk size the trace moves on anyway and says so (QA FR1-6)
	-- one more try before dropping: retries are paced by the real clock while this bound counts
	-- checkpoints, so at 64x a chunk can reach it before any paced retry (QA WP14-1)
	if #T.lines >= 2 * H.TRACE_CHUNK and not T.saved and not H.flush_trace() then
		-- the unsaved lines are dropped and the same file number is written next, so the readers
		-- see no gap (FR2-4); the lines its last good write holds are kept (FR3-1)
		local kept = T.saved_n or 0
		H.log_event("trace_write_failed", { chunk = T.chunk, checkpoints = #T.lines - kept })
		T.n = T.n - (#T.lines - kept)
		for n = #T.lines, kept + 1, -1 do T.lines[n] = nil end
	end
	if #T.lines >= H.TRACE_CHUNK and T.saved then
		T.lines, T.chunk, T.saved_n = {}, T.chunk + 1, 0
	end
	if T.chunk >= H.TRACE_MAX_CHUNKS then
		T.full = true
		H.log_event("trace_full", { checkpoints = T.n })
		return
	end
	T.lines[#T.lines + 1] = json.encode(cp)
	T.n = T.n + 1
	-- Waiting for the paced write (issue #14, paced_write), except a chunk that has just become full:
	-- written at once, since the chunk moves on only once on disk, and only at that one count, so
	-- a failing write is retried by the paced write, not on every checkpoint (QA CR14-3, XFA-3).
	-- The drop at twice the chunk size above reads T.saved, which is false while lines wait; it
	-- tries the write itself first, so it drops only after a write that has just failed (QA
	-- TA14-10, WP14-1).
	T.saved = false
	if #T.lines == H.TRACE_CHUNK then H.flush_trace() end
end

-- Write the current events chunk if records were added since the last write; start the next chunk
-- once this one is full. Called about once a real second (paced_write), when a chunk fills, and
-- when a mission ends, a stop looks or the state changes (issue #14).
-- Write the last file's "copy stops here" record; retried each flush until it lands, since a
-- copy that is cut off without it reads as complete (QA FR6-4). E.full is set either way: the
-- copy itself stops at the cap.
function H.flush_final()
	local E = H.evfile
	E.full = true
	if write_atomic(string.format("events-%04d.txt", E.chunk), table.concat(E.lines, "\n") .. "\n") then
		E.written = E.base + #E.lines
		E.final_pending, E.dirty = false, false
	end
end

function H.flush_evfile()
	local E = H.evfile
	if E.final_pending then H.flush_final() return end
	if not E.dirty or E.full then return end
	-- a failed write (a reader holding the file on Windows) stays dirty and is tried again; the
	-- chunk is left behind only once it is on disk
	local saved = write_atomic(string.format("events-%04d.txt", E.chunk), table.concat(E.lines, "\n") .. "\n")
	if not saved then
		-- a write that keeps failing (disk full, permissions) must not let the chunk grow without
		-- bound (QA FR1-6): at twice its size those records are dropped and the same chunk number is
		-- written next, so the files stay numbered without a gap for the readers (QA FR2-4)
		if #E.lines < 2 * H.EVFILE_CHUNK then return end
		-- keep the records this chunk already has on disk (its last good write), drop the rest
		-- (QA FR3-1: dropping them all let the next write erase what was saved)
		local kept = E.written - E.base
		local lost = #E.lines - kept
		for n = #E.lines, kept + 1, -1 do E.lines[n] = nil end
		E.dirty = false
		H.log_event("events_write_failed", { chunk = E.chunk, records = lost })
		return
	end
	E.written = E.base + #E.lines
	E.dirty = false
	if #E.lines >= H.EVFILE_CHUNK then
		E.base, E.lines, E.chunk = E.base + #E.lines, {}, E.chunk + 1
		if E.chunk >= H.EVFILE_MAX_CHUNKS - 1 and not E.closing then
			-- the last file gets one record saying the copy stops here, so a reader of a stopped
			-- session can tell a cut-off copy from a complete one (QA WP-3)
			E.closing = true
			H.log_event("events_on_disk_full", { records = E.written })
			E.final_pending = true
			H.flush_final()
		end
	end
end

H.poll_last_sec = nil
-- Called once per gameplay frame from frame_body (inside its own pcall).
function H.observe_frame()
	if not mn.isInMission() then return end
	local t = now_t() or 0
	local sec = math.floor(t / H.POLL_EVERY_SEC)
	if H.poll_last_sec ~= sec or H.poll_mark.epoch ~= H.run_epoch then
		H.poll_last_sec = sec
		local ok, err = pcall(poll_changes)
		if not ok then H.record_fault("look", err) end
		if H.dmg_window_sec ~= nil and H.dmg_window_sec ~= math.floor(t) then flush_damage() end
	end
	-- the disk copies are written by H.frame's paced write, not here (issue #14)
	local ok, err = pcall(trace_frame)
	-- counted only: what is lost is a checkpoint and no event record. The two notices logged there
	-- are written by H.log_event, which has a guard of its own.
	if not ok then H.note_error(err) end
end

-- A look before `fsoctl stop` ends the engine (issue #32 item 11). stop's SIGTERM becomes SDL's
-- quit event, and from gameplay that closes the mission, so H.final_look runs there (On State
-- End) and is the better look: it comes after the last simulated frame. From the pause screen
-- (or a screen over the paused mission) the quit closes nothing, and the changes since the last
-- once-a-second pass were never compared: an advance pauses, then stop, and its last second was
-- lost. So the look runs except where the engine's own will (gameplay, both hooks installed;
-- the death screens get both, harmlessly, since the final look compares against this one; read
-- from the source, not run). The state is read on the look's frame and the quit acts a moment
-- later: a pause posted in between (an advance's own pause racing the stop) leaves that stop
-- without either look. The look compares every goal and event, marks its records closing_look (the mission did not end, so
-- not final_look) and writes the event log to disk. It does not end the run's looks (P.final):
-- a stop that does not follow (its command timed out, the stop was interrupted) leaves the run
-- watched as before, and a later final look compares against what this one saw, so nothing is
-- logged twice (QA CR-1/CR-6).
H.handlers.closing_look = function()
	-- first, whatever follows: a stop from unpaused gameplay (the engine's own look) or from a
	-- menu writes no copy here otherwise, and the paced write's last real second would rest on the
	-- shutdown hooks alone (issue #14 QA WP14-9)
	H.flush_copies()
	local P = H.poll_mark
	if not mn.isInMission() or P.final or P.epoch ~= H.run_epoch then
		return { looked = false, why = "no mission the bridge is watching" }
	end
	if H.state_name() == "GS_STATE_GAME_PLAY" and not H.in_dialog
		and H.hooks_status["On State End"] == "installed"
		and H.hooks_status["On Mission About To End"] == "installed" then
		return { looked = false, why = "the engine's own final look runs on this stop" }
	end
	H.flush_damage()
	local ok, err = pcall(poll_changes, "closing_look")
	if not ok then H.record_fault("look", err) end
	-- The look's own record, after the look and only when it ran whole, as H.final_look does:
	-- `checks` reads this record as "the run was looked at to its end", and a look that raised
	-- part-way compared only some goals and events (QA WP-1). Before the write below, so the
	-- record is on disk with what the look found.
	if ok then
		H.log_event("closing_look", { mission_time = mn.getMissionTime(), state = H.state_name() })
	end
	local eok, eerr = pcall(H.flush_evfile)     -- each in its own pcall (QA FR14-6)
	if not eok then H.note_error(eerr) end
	-- the trace's last checkpoints too, reported apart (issue #14 QA CR14-6, XFA-5)
	local tok, tsaved = pcall(H.flush_trace)
	if not tok then H.note_error(tsaved) end
	-- saved: whether the log reached the disk (a busy file on Windows can refuse it, QA XFA-8;
	-- a full on-disk copy holds none of these records either, QA FR-5)
	return { looked = ok, saved = not H.evfile.dirty and not H.evfile.full,
	         trace_saved = tok and tsaved == true,
	         full = H.evfile.full or nil, failed = (not ok) and H.decode_error(err) or nil }
end

H.handlers.trace_status = function()
	local T = H.trace
	-- written first, so on_disk matches checkpoints unless the write fails (QA SL-3)
	local ok, err = pcall(H.flush_trace)
	if not ok then H.note_error(err) end
	-- checkpoints: taken; on_disk: what diverge can read now (equal unless the write just above
	-- failed; issue #14 QA XFA-2, CR14-4, TA14-7)
	local on_disk = T.n - #T.lines + (T.saved and #T.lines or (T.saved_n or 0))
	return { checkpoints = T.n, on_disk = on_disk,
	         chunks = T.chunk + (#T.lines > 0 and 1 or 0), full = T.full,
	         last = T.last or json.null, every_sec = H.TRACE_EVERY_SEC }
end

-- ---- events and damage commands -----------------------------------------------------------------
H.EVENTS_READ_MAX = 1000

-- Records from index `since` on (0 or nil: the oldest kept), at most `limit`, optionally only
-- the kinds listed. `next` is the cursor for the following call; `dropped` is true when records
-- after `since` were already pushed out of the log.
function H.read_events(since, limit, kinds)
	local L = H.evlog
	local asked = tonumber(since) or 0
	since = math.max(asked, L.first)
	limit = math.min(math.max(tonumber(limit) or 200, 1), H.EVENTS_READ_MAX)
	local want
	if type(kinds) == "table" and #kinds > 0 then
		want = {}
		for _, k in ipairs(kinds) do want[k] = true end
	end
	local out, i = {}, since
	while i < L.next and #out < limit do
		local r = L.buf[i]
		if r and (not want or want[r.k]) then out[#out + 1] = r end
		i = i + 1
	end
	-- The current second's damage is not logged yet: shown here, provisional, when the read has
	-- reached the end of the log and damage is wanted.
	local open = json.null
	if i >= L.next and (not want or want.damage) then
		local rows = H.open_damage()
		if #rows > 0 then open = rows end
	end
	return { events = out, next = i, first = L.first, dropped = asked > 0 and asked < L.first,
	         open_damage = open }
end

-- What this session's log rests on: the hooks' status and this machine's part in the run's game
-- (nil before a run). fsoctl turns it into the reply's `not_recorded` (checks.unwritten, which
-- has the one table of kinds and hooks) and does not pass it on; faults, the session's by place (nil
-- without one), becomes the reply's `bridge_faults`.
local function cover()
	return { hooks = H.hooks_status, mp = H.run_mark.mp,
	         poll_events = H.switches.poll_events == true,
	         faults = next(H.session_faults) and H.session_faults }
end

H.handlers.events = function(args)
	local out = H.read_events(args.since, args.limit, args.kinds)
	out.cover = cover()
	return out
end

H.handlers.damage = function(args)
	if H.ledger_epoch ~= H.run_epoch then H.ledger, H.ledger_epoch = {}, H.run_epoch end
	local rows = {}
	for _, r in pairs(H.ledger) do
		if not args.target or string.lower(r.target) == string.lower(tostring(args.target)) then
			rows[#rows + 1] = r
		end
	end
	table.sort(rows, function(a, b)
		if a.hull + a.shield ~= b.hull + b.shield then return a.hull + a.shield > b.hull + b.shield end
		-- names only (json.null would sort by its table address): ties sort the same every run
		local function name(v) return v == json.null and "" or tostring(v) end
		return name(a.target) .. "|" .. name(a.attacker) .. "|" .. name(a.weapon) .. "|" .. name(a.source)
			< name(b.target) .. "|" .. name(b.attacker) .. "|" .. name(b.weapon) .. "|" .. name(b.source)
	end)
	local limit = math.min(tonumber(args.limit) or 50, 500)
	local out = {}
	for i = 1, math.min(#rows, limit) do out[i] = shown(rows[i]) end
	-- why: only when the ledger is not fed (no hook in this build, or a client: issue #83).
	-- By the role of the run the ledger describes, so the answer outlives the mission.
	local blind = H.damage_blind(H.run_mark.mp)
	-- bridge_faults: the bridge failed in this run, so hits may be missing from the totals (#105)
	return { rows = out, total_rows = #rows, available = blind == nil, why = blind,
	         bridge_faults = next(H.faults_of_run()) and H.faults or nil }
end

-- ---- sitrep ------------------------------------------------------------------------------------
local function bearing_of(me, other)
	local d = sub3(other.Position, me.Position)
	return r2(len3(d)), ship_local(me, d, true) or json.null
end

local function pct(left, max)
	if type(left) ~= "number" or type(max) ~= "number" or max <= 0 then return json.null end
	return r1(left * 100 / max)
end

-- The player's own state for sitrep: hull, shields, energy, ammo, target.
local function sitrep_player(me)
	local p = { name = me.Name, class = try(function() return me.Class.Name end, json.null),
		hull_pct = pct(try(function() return me.HitpointsLeft end), me.HitpointsMax),
		shield_pct = pct(try(function() return me.Shields.CombinedLeft end),
		                 try(function() return me.Shields.CombinedMax end)),
		weapon_energy_pct = pct(try(function() return me.WeaponEnergyLeft end),
		                        try(function() return me.WeaponEnergyMax end)),
		afterburner_pct = pct(try(function() return me.AfterburnerFuelLeft end),
		                      try(function() return me.AfterburnerFuelMax end)),
		countermeasures = try(function() return me.CountermeasuresLeft end, json.null),
		speed = r1(try(function() return len3(me.Physics.Velocity) end, 0)),
		target = json.null, secondary_ammo = {} }
	local quads = try(function()
		if #me.Shields ~= 4 then return nil end
		return { r1(me.Shields[1]), r1(me.Shields[2]), r1(me.Shields[3]), r1(me.Shields[4]) }
	end, nil)
	p.shield_quadrants = quads or json.null
	pcall(function()
		local banks = me.SecondaryBanks
		for i = 1, #banks do
			local b = banks[i]
			p.secondary_ammo[#p.secondary_ammo + 1] = { weapon = b.WeaponClass.Name, ammo = b.AmmoLeft }
		end
	end)
	local t = me.Target
	if t and t:isValid() and t:getBreedName() == "Ship" then
		local range, dir = bearing_of(me, t)
		p.target = { name = t.Name, range = range, direction = dir,
		             hull_pct = pct(try(function() return t.HitpointsLeft end), t.HitpointsMax) }
	end
	return p
end

-- Hostile ships within `radius`, nearest first; targeting_me = their target is the player.
-- Returns all of them (the caller keeps the first `limit`).
local function sitrep_threats(me, radius)
	local my_team, my_sig = me.Team, me:getSignature()
	local found = {}
	for i = 1, #mn.Ships do
		local s = mn.Ships[i]
		if s:getSignature() ~= my_sig and try(function() return s.Team:attacks(my_team) end, false) then
			local range, dir = bearing_of(me, s)
			if range <= radius then
				local st = s.Target
				found[#found + 1] = { name = s.Name, class = try(function() return s.Class.Name end, json.null),
					range = range, direction = dir,
					hull_pct = pct(try(function() return s.HitpointsLeft end), s.HitpointsMax),
					targeting_me = st ~= nil and st:isValid() and st:getSignature() == my_sig }
			end
		end
	end
	table.sort(found, function(a, b) return a.range < b.range end)
	return found
end

-- Where `other` is for the player (nulls without a player ship): how far, and which way.
local function seen_by(me, other)
	if not me then return json.null, json.null end
	return bearing_of(me, other)
end

-- Weapons homing on ship `me`, nearest first, with time to impact at their speed. When `me` is not
-- the player's ship (escort = true), the direction is the one from the player's ship `viewer` (nil
-- once it is dead), with its range as your_range, and fired_by names the ship to go after.
local function sitrep_incoming(me, escort, viewer)
	local my_sig = me:getSignature()
	local inc = {}
	for i = 1, #mn.Weapons do
		local w = mn.Weapons[i]
		local h = try(function() return w.HomingObject end, nil)
		if h and h:isValid() and h:getSignature() == my_sig then
			local range, dir = bearing_of(me, w)
			local speed = try(function() return len3(w.Physics.Velocity) end, 0)
			inc[#inc + 1] = { weapon = try(function() return w.Class.Name end, json.null),
			                  range = range, direction = dir,
			                  eta = speed > 0 and r2(range / speed) or json.null }
			if escort then
				local e = inc[#inc]
				e.your_range, e.direction = seen_by(viewer, w)
				e.fired_by = (H.who(w)) or json.null
			end
		end
	end
	table.sort(inc, function(a, b) return a.range < b.range end)
	return inc
end

-- How many of ship s's working guns have the ship with signature `sig` as their target. A big
-- ship's guns pick targets of their own (turret_enemy_objnum, aiturret.cpp), so a cruiser can shell
-- a freighter while its own Target is something else, or nothing. The engine looks at a gun's target
-- again only while it runs the gun (aicode.cpp ai_process_subobjects, aiturret.cpp
-- ai_turret_execute_behavior), so one that is destroyed or locked keeps its last: those do not
-- count. A ship told to play dead keeps its guns' targets and its own the same way, and nothing Lua
-- can read tells that (its order is cleared with the others): the guide says so.
local function turrets_on(s, sig)
	local n = 0
	for i = 1, #s do
		local gun = s[i]
		local t = gun.Target
		if t and t:isValid() and t:getSignature() == sig and gun.HitpointsLeft > 0
		   and not gun.TurretLocked then n = n + 1 end
	end
	return n
end

-- Threats to another ship (issue #96, escort missions): its state, the weapons homing on it and the
-- ships that target it, whatever their team (a turncoat wing is Neutral, not Hostile), the player's
-- own ship apart. range is from that ship, your_range and direction from the player. Nearest to it
-- first, `limit` of each, with the totals beside them.
local function sitrep_protect(name, me, limit)
	H.require_ship(name)
	local ship = mn.Ships[name]
	if not named(ship, name) then
		H.raise(name .. " is not in the mission now", "it is a wing, or has not arrived, left or died")
	end
	local sig = ship:getSignature()
	local yours, dir = seen_by(me, ship)
	local out = { name = ship.Name, class = try(function() return ship.Class.Name end, json.null),
		hull_pct = pct(try(function() return ship.HitpointsLeft end), ship.HitpointsMax),
		shield_pct = pct(try(function() return ship.Shields.CombinedLeft end),
		                 try(function() return ship.Shields.CombinedMax end)),
		your_range = yours, direction = dir, incoming = {}, attackers = {} }
	local inc, found = sitrep_incoming(ship, true, me), {}
	for i = 1, #mn.Ships do
		local s = mn.Ships[i]
		local t, guns = s.Target, turrets_on(s, sig)
		local aimed = t ~= nil and t:isValid() and t:getSignature() == sig
		if (aimed or guns > 0) and not (me and s:getSignature() == me:getSignature()) then
			yours, dir = seen_by(me, s)
			found[#found + 1] = { name = s.Name, class = try(function() return s.Class.Name end, json.null),
				team = try(function() return s.Team.Name end, json.null), range = (bearing_of(ship, s)),
				your_range = yours, direction = dir, turrets = guns,
				dying = try(function() return s:isDying() end, json.null),
				hull_pct = pct(try(function() return s.HitpointsLeft end), s.HitpointsMax) }
		end
	end
	table.sort(found, function(a, b) return a.range < b.range end)
	for i = 1, math.min(#inc, limit) do out.incoming[i] = inc[i] end
	for i = 1, math.min(#found, limit) do out.attackers[i] = found[i] end
	out.incoming_total, out.attackers_total = #inc, #found
	return out
end

H.handlers.sitrep = function(args)
	if not mn.isInMission() then
		H.raise("not in a mission (state " .. H.state_name() .. ")", "wait for GS_STATE_GAME_PLAY")
	end
	local me = H.player_ship()
	local out = { mission = H.run_name(), mission_time = now_t() or json.null,
	              state = H.state_name(), player = json.null, threats = {}, incoming = {},
	              goals = {}, recent = {} }
	local radius = tonumber(args.radius) or 5000
	local limit = math.min(tonumber(args.limit) or 8, 50)
	if me then
		out.player = sitrep_player(me)
		local found = sitrep_threats(me, radius)
		for i = 1, math.min(#found, limit) do out.threats[i] = found[i] end
		out.threats_in_range = #found
		local inc = sitrep_incoming(me)
		for i = 1, math.min(#inc, limit) do out.incoming[i] = inc[i] end
		out.incoming_total = #inc          -- the list above is cut at `limit` (issue #33)
	end
	if args.protect ~= nil then out.protect = sitrep_protect(tostring(args.protect), me, limit) end
	for i = 1, #mn.Goals do
		local g = mn.Goals[i]
		out.goals[#out.goals + 1] = { name = g.Name, status = H.goal_text(g) }
	end
	local recent = H.read_events(H.evlog.next - 200, 200,
		{ "death", "message", "player_lethal_hit", "goal", "collision", "arrive", "depart" })
	local n = #recent.events
	for i = math.max(1, n - 9), n do out.recent[#out.recent + 1] = recent.events[i] end
	out.cover = cover()
	return out
end

-- ---- summary (the shape of FSO #7897's -sim_result) ---------------------------------------------
H.handlers.summary = function()
	local goals = {}
	for i = 1, #mn.Goals do
		local g = mn.Goals[i]
		goals[#goals + 1] = { name = g.Name, type = try(function() return g.Type end, json.null),
		                      status = H.goal_text(g) }
	end
	local term = H.termination
	if not term then term = mn.isInMission() and "running" or "not_in_mission" end
	-- What the two hooks behind this would have said; before a first run nothing is missed.
	local lacks = {}
	for _, h in ipairs(H.run_mark.mission == nil and {} or {
		{ "On Ship Death Started", "the player's death would not show here" },
		{ "On Mission About To End", "the mission's end would not show here" } }) do
		local status = H.hooks_status[h[1]]
		if status ~= "installed" then
			lacks[#lacks + 1] = h[2] .. ": the " .. h[1] .. " hook is not installed ("
				.. tostring(status) .. ")"
		end
	end
	for where, err in pairs(H.faults_of_run()) do
		lacks[#lacks + 1] = "a death or an end may not show here: the bridge met an error in this "
			.. "run (" .. where .. ": " .. err .. ")"
	end
	local note = #lacks > 0 and table.concat(lacks, "; ") or json.null
	return { schema = 1, mission = H.run_name(), seed = H.switches.seed or json.null,
	         fixed_dt = json.null, max_sim_time = json.null,
	         simulated_seconds = now_t() or json.null, time_limit_reached = false,
	         termination = term, termination_note = note, goals = goals, gameplay_frames = H.gameplay_frames,
	         events_logged = H.evlog.next - 1, events_on_disk = H.evfile.written,
	         events_on_disk_full = H.evfile.full, trace_checkpoints = H.trace.n }
end

-- ---- wait (bridge side) -------------------------------------------------------------------------
-- The condition kinds of `check`, tested every frame; the reply comes on the first frame it holds,
-- with that frame and mission time. A wait that refuses (bad name) refuses at once. fsoctl sends
-- wait_cancel with the wait's seq when its own timeout passes.
H.waits = {}

-- A damage or collision condition with no baseline (or "now") counts from the moment the bridge
-- takes the command: the baseline is taken here, so no session counter travels on the wire or
-- into the journal (a replay re-sends the same args into a session whose counters differ).
function H.claim_cond(cond)
	if type(cond) ~= "table" then return cond end
	if cond.kind == "damage" then
		local v = type(cond.value) == "table" and cond.value or {}
		if v.since == nil or v.since == "now" then
			local nv = {}
			for k, x in pairs(v) do nv[k] = x end
			nv.since = H.hit_seq
			return { kind = "damage", value = nv }
		end
	elseif cond.kind == "collision" and (cond.value == nil or cond.value == "now") then
		return { kind = "collision", value = H.collisions_total }
	end
	return cond
end

-- Wall-clock seconds for bridge-side deadlines. time.getCurrentTime is real time "regardless of
-- whether the game has changed time compression or been paused" (time_lib.cpp, since 2018).
-- Not summed ba.getRealFrametime: the engine does not update it while paused, so each paused
-- frame adds the last gameplay frame's time again, and under the death popup the frame hook runs
-- twice per frame (QA FR1-1); that sum is only the fallback.
function H.now_real()
	local ok, s = pcall(function() return time.getCurrentTime():getSeconds() end)
	if ok and type(s) == "number" then return s end
	return H.real_sec
end

-- Deadline for a deferred command: `deadline_sec` from the caller (its own timeout plus slack),
-- so a wait or advance whose caller was killed ends instead of running for the session.
local function deadline_of(args)
	local d = tonumber(args.deadline_sec)
	return d and d > 0 and (H.now_real() + d) or nil
end

H.handlers.wait = function(args, seq)
	local cond = H.claim_cond(args)
	local first = H.handlers.check(cond)          -- refusals (bad kind, bad name) happen here
	if first.met then return { met = true, detail = first.detail, frame = H.gameplay_frames,
	                           t = now_t() or json.null } end
	local w = { cancelled = false, deadline = deadline_of(args) }
	H.waits[seq] = w
	H.timers[#H.timers + 1] = {
		tick = function()
			if w.cancelled then H.waits[seq] = nil H.forget_claim(seq) return true end
			if w.deadline and H.now_real() >= w.deadline then
				H.waits[seq] = nil
				H.log_event("expired", { cmd = "wait", seq = seq })
				H.reply(seq, false, "wait expired in the bridge: its deadline passed",
				        "the caller's own timeout ends a wait 30 s before this")
				return true
			end
			-- A condition can become one that cannot be met while the wait runs: a damage wait
			-- taken before the mission on a session that turns out to be a client (issue #83),
			-- a name that is not in the mission once it loads. That refusal is the wait's
			-- answer, with its own reason and hint (exit 7), and no fault of the bridge: it is
			-- caught here so the timer loop does not count it as one. Any other error is
			-- counted and answered as a Lua error, as the loop and on_error would (done here:
			-- handing it on would take error(), which FSO makes fatal).
			local ok, r = pcall(H.handlers.check, cond)
			if not ok then
				local msg, hint, kind = H.decode_error(r)
				H.waits[seq] = nil
				if kind == "refused" then
					H.reply(seq, false, msg, hint, "refused")
				else
					H.note_error(r)
					H.reply(seq, false, "wait stopped by a Lua error: " .. msg,
					        "see bridge_info last_error", "script_error")
				end
				return true
			end
			if r.met then
				H.waits[seq] = nil
				H.reply(seq, true, { met = true, detail = r.detail, frame = H.gameplay_frames,
				                     t = now_t() or json.null })
				return true
			end
			w.last = r.detail
			return false
		end,
		on_error = function(err)
			H.waits[seq] = nil
			H.reply(seq, false, "wait stopped by a Lua error: " .. H.decode_error(err),
			        "see bridge_info last_error", "script_error")
		end,
	}
	return H.DEFERRED
end

H.handlers.wait_cancel = function(args)
	local w = H.waits[tonumber(args.seq)]
	if not w then return { cancelled = false, reason = "no matching wait" } end
	w.cancelled = true
	return { cancelled = true, last = w.last or json.null }
end

-- ---- advance ------------------------------------------------------------------------------------
-- Run the mission for `seconds` of mission time (or until `until` = {kind, value} holds, or an
-- interrupt fires), then pause it, so the time an agent spends thinking never moves the game.
-- Interrupts (strings): "player_hit", "player_hull_below:N", "message", "death", "death:NAME",
-- "arrive", "depart", "goal", "event", "collision". The reply carries what happened meanwhile.
H.ADVANCE_RESUME_FRAMES = 60   -- frames allowed for a posted resume or pause to take effect
H.advancing = nil

H.INTERRUPT_HOOKS = { player_hit = { "On Ship Damage" }, death = { "On Ship Death Started" },
                      arrive = { "On Ship Arrive" }, depart = { "On Ship Depart" },
                      message = { "On Message Received", "On HUD Message Received" } }

local function interrupt_matcher(list)
	local rules = {}
	for _, it in ipairs(type(list) == "table" and list or {}) do
		local name, arg = string.match(tostring(it), "^([%w_]+):?(.*)$")
		if name == nil then H.raise("bad interrupt " .. tostring(it), "e.g. player_hit, death:Alpha 2") end
		rules[#rules + 1] = { name = name, arg = arg }
	end
	local known = { player_hit = true, player_hull_below = true, message = true, death = true,
	                arrive = true, depart = true, goal = true, event = true, collision = true }
	for _, r in ipairs(rules) do
		if not known[r.name] then
			H.raise("unknown interrupt " .. r.name, "player_hit, player_hull_below:N, message, death[:NAME], "
			        .. "arrive, depart, goal, event, collision")
		end
		if r.name == "player_hull_below" and not tonumber(r.arg) then
			H.raise("player_hull_below needs a percentage", "e.g. player_hull_below:50")
		end
		-- an interrupt fed by an engine hook can only fire if that hook is installed here: this
		-- bridge's own status is the one check, whatever sent the advance (fsoctl, a replay;
		-- and an install can fail) (QA FR7-1, FR8-4)
		local need = H.INTERRUPT_HOOKS[r.name]
		if need then
			local live = false
			for _, h in ipairs(need) do if H.hooks_status[h] == "installed" then live = true end end
			if not live then
				H.raise("the " .. r.name .. " interrupt needs the " .. table.concat(need, " or ")
				        .. " hook, which is not installed here (" .. tostring(H.hooks_status[need[1]]) .. ")",
				        "see bridge_info; use player_hull_below:N or a wait_for condition instead")
			end
		end
	end
	local function match_rec(rec)
		for _, r in ipairs(rules) do
			if r.name == "message" and (rec.k == "message" or rec.k == "hud") then return r end
			if r.name == "death" and rec.k == "death" and (r.arg == "" or string.lower(rec.ship) == string.lower(r.arg)) then return r end
			if (r.name == rec.k) and (r.name == "arrive" or r.name == "depart" or r.name == "goal"
			                          or r.name == "event" or r.name == "collision") then return r end
		end
		return nil
	end
	return rules, match_rec
end

-- The player's hull in percent, or nil when there is no player ship or it cannot be read.
local function player_hull()
	local me = H.player_ship()
	if not me then return nil end
	local v = pct(try(function() return me.HitpointsLeft end), me.HitpointsMax)
	return type(v) == "number" and v or nil
end

local function player_brief()
	local me = H.player_ship()
	if not me then return json.null end
	return { name = me.Name, hull_pct = pct(try(function() return me.HitpointsLeft end), me.HitpointsMax),
	         shield_pct = pct(try(function() return me.Shields.CombinedLeft end),
	                          try(function() return me.Shields.CombinedMax end)) }
end

-- Refuse an advance the game cannot run now; return the starting state, seconds and condition.
local function advance_check(args)
	if not mn.isInMission() then
		H.raise("not in a mission (state " .. H.state_name() .. ")", "wait for GS_STATE_GAME_PLAY")
	end
	-- fsoctl refuses this for a session launched with a match role; a session without one can
	-- be driven into a multiplayer game through the menus, and only the engine knows (issue
	-- #83 QA: there a player_hit interrupt on a client could never fire). In a mission the
	-- answer is settled.
	if H.in_multiplayer() then
		H.raise("advance pauses the game, which a multiplayer session cannot do alone (the "
		        .. "engine says " .. tostring(ba.getCurrentMPStatus()) .. ")",
		        "use wait_for and pilot in a match")
	end
	local st = H.state_name()
	if st ~= "GS_STATE_GAME_PLAY" and st ~= "GS_STATE_GAME_PAUSED" then
		H.raise("cannot advance from state " .. st, "the mission must be playing or paused")
	end
	if H.in_dialog then H.raise("a dialog is up: " .. tostring(H.popup), "answer the popup first") end
	if H.advancing then
		H.raise("an advance is already running (seq " .. tostring(H.advancing.seq) .. ")",
		        "wait for it, or advance_cancel (with no seq it cancels the running one)")
	end
	if H.piloting then H.raise("a pilot command is flying", "wait for it to finish") end
	local seconds = tonumber(args.seconds)
	if seconds ~= nil and (seconds <= 0 or seconds > 3600) then
		H.raise("seconds must be in (0, 3600]", "split longer runs")
	end
	local cond = args["until"]
	if seconds == nil and type(cond) ~= "table" then
		H.raise("give seconds, until, or both", "e.g. seconds=10")
	end
	if type(cond) == "table" then
		cond = H.claim_cond(cond)
		H.handlers.check(cond)   -- refuse a bad condition now
	end
	return st, seconds, cond
end

-- The running advance's state. player_hit reads the per-hit record from hits0 on, not the
-- per-second damage log: a hit is seen on its own frame, and a hit from before the advance never
-- counts. counts0: the per-kind totals at the start, for event_counts.
local function advance_new(args, seq, seconds, cond)
	local me = H.player_ship()
	local A = { seq = seq, deadline = deadline_of(args), seconds = seconds, cond = cond,
	            me_name = me and me.Name or nil, pause_after = args.pause_after ~= false,
	            start_cursor = H.evlog.next, start_frames = H.gameplay_frames, hits0 = H.hit_seq,
	            counts0 = {}, phase = "resume", waited = 0, carried = 0 }
	local rules, match_rec = interrupt_matcher(args.interrupts)
	for _, r in ipairs(rules) do
		if r.name == "player_hull_below" then A.hull_floor = tonumber(r.arg) end
		if r.name == "player_hit" then A.watch_hits = true end
	end
	A.match_rec = match_rec
	for k, n in pairs(H.evlog.counts) do A.counts0[k] = n end
	return A
end

local function advance_finish(A)
	local od = H.open_damage()
	A.open_damage = #od > 0 and od or json.null   -- the same shape the events reply uses
	H.watchers[A] = nil
	H.advancing = nil
	local digest = H.read_events(A.start_cursor, 30)
	-- per-kind totals kept by log_event, so records pushed out of the ring still count
	local counts = {}
	for k, n in pairs(H.evlog.counts) do
		if n > (A.counts0[k] or 0) then counts[k] = n - (A.counts0[k] or 0) end
	end
	if counts.damage then
		counts.damage = counts.damage - A.carried
		if counts.damage <= 0 then counts.damage = nil end
	end
	H.reply(A.seq, true, { stopped_because = A.reason, mission_time = now_t() or json.null,
		ran_seconds = A.start_t and r2((now_t() or A.start_t) - A.start_t) or 0,
		frames = H.gameplay_frames - A.start_frames, paused = H.state_name() == "GS_STATE_GAME_PAUSED",
		interrupt = A.hit or json.null, player = player_brief(),
		event_counts = setmetatable(counts, { __jsontype = "object" }),
		events = digest.events, events_truncated = digest.next < H.evlog.next,
		-- true when the ring had pushed out records of this advance before the digest was
		-- read: `events` are then the oldest still kept, not the advance's first
		events_dropped = digest.dropped,
		damage_carried_in = A.carried, open_damage = A.open_damage,
		-- the record after the last one SHOWN: `events` from here goes on with what a cut
		-- digest left out. (It was the log's end, which skipped them.)
		cursor = digest.next, cover = cover() })
end

-- Why a running advance stops on this frame, or nil to keep running (sets A.hit for interrupts).
local function advance_stop_reason(A)
	if not mn.isInMission() then return "mission_end" end
	if not H.player_ship() then return "player_dead" end
	if H.in_dialog then return "popup" end
	if H.state_name() ~= "GS_STATE_GAME_PLAY" then return "left_gameplay" end
	if A.reason == "expired" or A.reason == "cancelled" then return A.reason end   -- stop and pause
	if A.hit then return "interrupt" end
	local h = A.watch_hits and H.hit_seq > A.hits0 and H.first_hit_on(A.hits0, A.me_name)
	if h then
		A.hit = { k = "player_hit", hit = h }
		return "interrupt"
	end
	if A.hull_floor and (player_hull() or 100) < A.hull_floor then
		A.hit = { k = "player_hull_below", hull_pct = player_hull() }
		return "interrupt"
	end
	if type(A.cond) == "table" and H.handlers.check(A.cond).met then return "condition" end
	if A.stop_at and (now_t() or 0) >= A.stop_at then return "time" end
	return nil
end

-- One frame of an advance: resume, run until a stop reason, pause, then reply. True when done.
local function advance_tick(A)
	if A.cancelled then
		-- a caller that timed out cancels: pause as for any stop, so a slow caller still finds
		-- the game waiting for it (QA WP-2)
		A.cancelled = false
		-- already pausing: it stopped for its own reason, which the reply keeps (QA FR6-6)
		if A.phase == "pausing" then return false end
		A.hit, A.reason = nil, "cancelled"
		if A.phase == "resume" then advance_finish(A) return true end
	end
	if A.deadline and H.now_real() >= A.deadline and A.phase ~= "pausing" then
		-- the caller is gone (it would have cancelled): stop and pause as for any reason
		A.deadline = nil
		H.log_event("expired", { cmd = "advance", seq = A.seq })
		A.hit, A.reason = nil, "expired"
		if A.phase == "resume" then advance_finish(A) return true end
	end
	if A.phase == "resume" then
		if H.state_name() ~= "GS_STATE_GAME_PLAY" or H.in_dialog then
			A.waited = A.waited + 1
			if A.waited > H.ADVANCE_RESUME_FRAMES then
				A.reason = "could_not_resume"
				advance_finish(A)
				return true
			end
			return false
		end
		A.phase, A.start_t = "run", now_t() or 0
		if A.seconds then A.stop_at = A.start_t + A.seconds end
	end
	if A.phase == "run" then
		A.reason = advance_stop_reason(A)
		if not A.reason then return false end
		if A.pause_after and A.reason ~= "mission_end" and A.reason ~= "popup"
				and H.state_name() == "GS_STATE_GAME_PLAY" then
			ba.postGameEvent(ba.GameEvents["GS_EVENT_PAUSE_GAME"])
			A.phase, A.waited = "pausing", 0
			return false
		end
		advance_finish(A)
		return true
	end
	-- pausing: reply once the pause shows (or give up after a bound and say so)
	A.waited = A.waited + 1
	if H.state_name() == "GS_STATE_GAME_PAUSED" or A.waited > H.ADVANCE_RESUME_FRAMES then
		advance_finish(A)
		return true
	end
	return false
end

local function advance_on_error(A, err)
	H.watchers[A] = nil
	H.advancing = nil
	-- keep the verb's promise that the game waits while the agent thinks
	-- only from the run phase: in "pausing" a pause is already posted (a second one would stack),
	-- and a popup must close first (QA FR1-8)
	local paused = false
	if A.pause_after and A.phase == "run" and not H.in_dialog
			and H.state_name() == "GS_STATE_GAME_PLAY" then
		paused = pcall(ba.postGameEvent, ba.GameEvents["GS_EVENT_PAUSE_GAME"])
	end
	H.reply(A.seq, false, "advance stopped by a Lua error: " .. H.decode_error(err)
	        .. (paused and " (a pause was requested)" or ""),
	        "see bridge_info last_error", "script_error")
end

H.handlers.advance = function(args, seq)
	local st, seconds, cond = advance_check(args)
	local A = advance_new(args, seq, seconds, cond)
	H.advancing = A
	H.watchers[A] = function(rec)
		-- a damage window logged now whose first hit came before this advance was taken is the
		-- previous advance's damage (QA FR1-3): counted apart (a window that also holds later
		-- hits of the same second goes with its first hit)
		if rec.k == "damage" and (tonumber(rec.first_n) or 0) <= A.hits0 then
			A.carried = A.carried + 1
		end
		if not A.hit and A.match_rec(rec) then A.hit = rec end
	end
	if st == "GS_STATE_GAME_PAUSED" then ba.postGameEvent(ba.GameEvents["GS_EVENT_PREVIOUS_STATE"]) end
	H.timers[#H.timers + 1] = {
		tick = function() return advance_tick(A) end,
		on_error = function(err) advance_on_error(A, err) end,
	}
	return H.DEFERRED
end

H.handlers.advance_cancel = function(args)
	local a = H.advancing
	local want = tonumber(args.seq)       -- no seq: cancel whichever advance is running
	if not (a and (want == nil or a.seq == want)) then
		return { cancelled = false, reason = "no matching advance" }
	end
	a.cancelled = true            -- the advance's own tick replies "cancelled" and cleans up
	return { cancelled = true }
end

return H
