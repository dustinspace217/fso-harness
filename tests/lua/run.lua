-- Unit tier for the bridge (QA finding TA-10). Runs the real fsoharness.lua under luajit against
-- the stand-in engine in stubs.lua.
--   luajit tests/lua/run.lua <path to fsoharness.lua> --list     print every test name
--   luajit tests/lua/run.lua <path to fsoharness.lua> <name>     run one test (exit 1 on failure)
-- tests/test_bridge_lua.py runs each test as its own pytest case.
local here = string.match(arg[0], "^(.*)/[^/]*$") or "."
package.path = here .. "/?.lua;" .. package.path
local json = require("dkjson")   -- loaded before stubs replace error(); dkjson keeps its own copy
local stubs = require("stubs")

local BRIDGE = arg[1]
local T = {}       -- name -> function(W, H)
local ORDER = {}   -- names in definition order, for --list

local function test(name, fn)
	T[name] = fn
	ORDER[#ORDER + 1] = name
end

-- ---- helpers -------------------------------------------------------------------------------

local function fail(msg) stubs.real_error(msg, 2) end

local function eq(got, want, what)
	if got ~= want then
		fail(string.format("%s: got %s, want %s", what or "value", tostring(got), tostring(want)))
	end
end

local function truthy(v, what) if not v then fail((what or "condition") .. " was false") end end

local function has(text, part, what)
	if not string.find(tostring(text), part, 1, true) then
		fail(string.format("%s: %q does not contain %q", what or "text", tostring(text), part))
	end
end

local function cache(W) return W.files["data/cache"] end

-- Lines in a file's text (nil: no file, 0 lines)
local function lines_in(text)
	local n = 0
	for _ in string.gmatch(text or "", "\n") do n = n + 1 end
	return n
end

-- Leave command `seq` in the channel folder, the way channel.py does.
local function send(W, seq, cmd, args)
	cache(W)[string.format("cmd-%06d.json", seq)] =
		json.encode({ seq = seq, cmd = cmd, args = args or json.null })
end

-- Return the decoded reply to `seq`, or nil when there is none yet.
local function reply(W, seq)
	local text = cache(W)[string.format("res-%06d.json", seq)]
	return text and json.decode(text)
end

local function frames(H, n, in_dialog)
	for _ = 1, n do H.frame(in_dialog == true) end
end

-- Send one command, run one frame, return its reply (which must exist).
local function call(W, H, seq, cmd, args)
	send(W, seq, cmd, args)
	frames(H, 1)
	local r = reply(W, seq)
	truthy(r, "a reply to " .. cmd)
	return r
end

local function heartbeat(W) return json.decode(cache(W)["ready.json"]) end

-- Load a fresh bridge into a fresh world; switches (a table) go into switches.txt first.
local function boot(W, switches)
	if switches then cache(W)["switches.txt"] = json.encode(switches) end
	if W.mp_status == nil and switches and switches.multi_role then
		W.mp_status = "MULTIPLAYER_MASTER"        -- a session with a role is in a multiplayer game
	end
	local H = dofile(BRIDGE)
	H.init()
	return H
end

-- ---- SA-1 / SF-2: names that go into sexps ----------------------------------------------------

test("quoted_refuses_delimiters_and_control_characters", function(W)
	local H = boot(W)
	for _, bad in ipairs({ "a!b", 'a"b', "a(b", "a)b", "a\nb", "a\1b", "" }) do
		truthy(not pcall(H.quoted, bad), "refusal of " .. string.format("%q", bad))
	end
	eq(H.quoted("Alpha 1"), "!Alpha 1!", "plain name")
end)

test("check_injection_never_reaches_the_engine", function(W)
	local H = boot(W)
	local inject = 'x" ( script-eval-num "return 0" ) "y'
	for i, kind in ipairs({ "event_true", "event_false", "destroyed", "departed" }) do
		local r = call(W, H, i, "check", { kind = kind, value = inject })
		eq(r.ok, false, kind .. " ok")
		eq(r.kind, "refused", kind .. " kind")
	end
	eq(#W.sexps, 0, "sexps evaluated")
end)

test("check_refuses_unknown_names_before_building_a_sexp", function(W)
	local H = boot(W)
	local r = call(W, H, 1, "check", { kind = "event_true", value = "No Such Event" })
	has(r.error, "no event named No Such Event")
	r = call(W, H, 2, "check", { kind = "destroyed", value = "Nobody" })
	has(r.error, "no ship named Nobody")
	-- "1" is not an event name even though the engine's indexer would read it as index 1.
	r = call(W, H, 3, "check", { kind = "event_true", value = "1" })
	has(r.error, "no event named 1")
	eq(#W.sexps, 0, "sexps evaluated")
end)

test("check_accepts_events_ships_wings_and_departed_ships", function(W)
	local H = boot(W)
	W.sexp_results["( is-event-true-delay !Destroy Iota! 0 )"] = true
	eq(call(W, H, 1, "check", { kind = "event_true", value = "Destroy Iota" }).result.met, true,
	   "event")
	eq(call(W, H, 2, "check", { kind = "destroyed", value = "Alpha" }).ok, true, "wing")
	eq(call(W, H, 3, "check", { kind = "departed", value = "Gone 1" }).ok, true, "departed ship")
	eq(call(W, H, 4, "check", { kind = "destroyed", value = "alpha 1" }).ok, true, "case")
end)

test("an_event_named_with_eval_is_read_without_the_gate_or_an_audit_line", function(W)
	-- issue #32 item 6: the bridge's own event read has a fixed operator and a name quoted() let
	-- through, so it runs no Lua whatever the name says; it is neither refused without the opt-in
	-- nor audited with it.
	W.events[#W.events + 1] = stubs.handle({ Name = "Re-evaluate" })
	local H = boot(W)
	eq(call(W, H, 1, "check", { kind = "event_true", value = "Re-evaluate" }).ok, true,
	   "without opt-in")
	cache(W)["allow_eval"] = ""
	H = boot(W)
	eq(call(W, H, 2, "check", { kind = "event_true", value = "Re-evaluate" }).ok, true, "opted in")
	eq(#W.printed, 0, "no audit line")
end)

test("a_caller_sexp_with_eval_is_still_held_to_the_opt_in", function(W)
	-- The gate stays on caller text (the sexp command).
	local H = boot(W)
	local r = call(W, H, 1, "sexp", { expr = '( script-eval "x" )' })
	eq(r.ok, false, "refused")
	eq(#W.sexps, 0, "not evaluated")
end)

test("sexp_refuses_text_the_engine_buffer_cannot_hold", function(W)
	local H = boot(W)
	local r = call(W, H, 1, "sexp", { expr = "( true " .. string.rep(" ", 8000) .. ")" })
	has(r.error, "characters")
	eq(#W.sexps, 0, "sexps evaluated")
end)

test("sexp_false_carries_a_note_that_it_may_not_have_parsed", function(W)
	local H = boot(W)
	local r = call(W, H, 1, "sexp", { expr = "( is-destroyed-delay 0 !Alpha 1! " })
	eq(r.result.value, false, "value")
	has(r.result.note, "did not parse")
	W.sexp_results["( true )"] = true
	eq(call(W, H, 2, "sexp", { expr = "( true )" }).result.note, nil, "note on true")
end)

test("lua_and_post_event_are_audited_in_the_log", function(W)
	cache(W)["allow_eval"] = ""
	local H = boot(W)
	eq(call(W, H, 1, "lua", { code = "return 1 + 1" }).result.value, "2", "lua value")
	call(W, H, 2, "post_event", { name = "GS_EVENT_QUIT_GAME" })
	eq(W.printed[1], "FSOH-AUDIT lua return 1 + 1", "lua audit")
	eq(W.printed[2], "FSOH-AUDIT post_event GS_EVENT_QUIT_GAME", "event audit")
end)

-- ---- CR-12 / SF-15: the state report ------------------------------------------------------------

test("state_reports_an_unquotable_event_as_unknown", function(W)
	W.events[#W.events + 1] = stubs.handle({ Name = "Say \"hi\"!" })
	local H = boot(W)
	local r = call(W, H, 1, "state", {})
	eq(r.ok, true, "report ok")
	eq(r.result.events[3].status, "unknown", "bad name")
	eq(r.result.events[1].status, "pending", "good name")
end)

test("state_lists_come_a_slice_at_a_time_and_say_when_more_follow", function(W)
	-- issue #33: goals and events were cut at the limit with nothing saying so
	W.events = {}
	for n = 1, 5 do W.events[n] = stubs.handle({ Name = "E" .. n }) end
	W.goals = { stubs.handle({ Name = "G1", isGoalSatisfied = 2 }),
	            stubs.handle({ Name = "G2", isGoalSatisfied = 2 }),
	            stubs.handle({ Name = "G3", isGoalSatisfied = 2 }) }
	local H = boot(W)
	local r = call(W, H, 1, "state", { limit = 2 }).result
	eq(#r.events, 2, "the first two events"); eq(r.events[1].name, "E1", "from the start")
	eq(r.events_total, 5, "how many there are"); eq(r.events_truncated, true, "more follow")
	eq(r.goals_total, 3, "goals say their total too"); eq(#r.goals, 2, "and come a slice at a time")
	eq(r.goals_truncated, true, "and say more follow")
	eq(r.offset, 0, "the slice starts at the beginning")
	r = call(W, H, 2, "state", { limit = 2, offset = 2 }).result
	eq(r.events[1].name, "E3", "the next slice starts where the last ended")
	eq(#r.events, 2, "two more"); eq(r.events_truncated, true, "one is still to come")
	eq(r.offset, 2, "the reply says which slice it is")
	eq(r.goals[1].name, "G3", "the goals' next slice"); eq(r.goals_truncated, false, "their last")
	r = call(W, H, 3, "state", { limit = 2, offset = 4 }).result
	eq(#r.events, 1, "the last one"); eq(r.events[1].name, "E5", "which")
	eq(r.events_truncated, false, "nothing follows"); eq(r.events_total, 5, "the total stays")
	eq(r.ships_truncated, false, "a slice past the ships says nothing follows")
	eq(#r.ships, 0, "and holds none")
	r = call(W, H, 4, "state", { limit = 2, offset = 9 }).result
	eq(#r.events, 0, "a slice past the end is empty"); eq(r.events_truncated, false, "and final")
	r = call(W, H, 5, "state", { limit = 5 }).result
	eq(r.events_truncated, false, "a list that fits exactly is not truncated")
	r = call(W, H, 6, "state", { limit = 2, offset = -3 }).result
	eq(r.offset, 0, "a negative offset reads from the start"); eq(r.events[1].name, "E1", "so")
	-- ships take the same slice (two in the stand-in's mission)
	r = call(W, H, 7, "state", { limit = 1, offset = 1 }).result
	eq(#r.ships, 1, "one ship in the second slice"); eq(r.ships[1].name, W.ships[2].Name, "the second")
	eq(r.ships_total, 2, "of two"); eq(r.ships_truncated, false, "and nothing after it")
	eq(call(W, H, 8, "state", { limit = 1 }).result.ships_truncated, true, "the first slice says more")
	-- a list that fits exactly is complete, for goals as for events
	eq(call(W, H, 9, "state", { limit = 3 }).result.goals_truncated, false, "three goals, limit 3")
	-- numbers a sender could get wrong
	r = call(W, H, 10, "state", { limit = 2, offset = 2.5 }).result
	eq(r.offset, 2, "a fractional offset is cut to a whole one"); eq(r.events[1].name, "E3", "so")
	r = call(W, H, 11, "state", { limit = 0 }).result
	eq(#r.events, 1, "a limit of 0 is read as 1, so a slice is never empty while more follow")
	eq(#call(W, H, 12, "state", { limit = "x" }).result.events, 5, "a limit that is no number is the default")
end)

test("state_unreadable_fields_are_null_and_ship_list_says_truncated", function(W)
	stubs.unset(W.ships[1], "HitpointsMax")                    -- the engine reports nil
	W.ships[1].isDying = function() local t = nil return t.x end  -- a plain Lua error
	W.ships[1].Class = {}                                         -- no Name to read
	local H = boot(W)
	local r = call(W, H, 1, "state", { limit = 1 })
	local s = r.result.ships[1]
	eq(s.hull_pct, nil, "hull_pct")           -- JSON null decodes to nil
	eq(s.dying, nil, "dying")
	eq(s.class, nil, "class")
	eq(#r.result.ships, 1, "listed")
	eq(r.result.ships_total, 2, "ships_total")
	eq(r.result.ships_truncated, true, "ships_truncated")
end)

-- ---- goals ------------------------------------------------------------------------------------

test("goal_conditions_parse_name_equals_status", function(W)
	local H = boot(W)
	eq(call(W, H, 1, "check", { kind = "goal", value = "Protect Iota=incomplete" }).result.met,
	   true, "incomplete")
	eq(call(W, H, 2, "check", { kind = "goal", value = "Protect Iota=complete" }).result.met,
	   false, "complete")
	has(call(W, H, 3, "check", { kind = "goal", value = "Protect Iota" }).error, "NAME=status")
	has(call(W, H, 4, "check", { kind = "goal", value = "A=B=complete" }).error,
	    "no goal named A=B")
end)

test("goal_status_values_map_and_unknown_values_are_not_guessed", function(W)
	-- QA finding TA-12: every status value must map to its own word; a value outside the map
	-- reads "unknown", not the "incomplete" the old fallback produced.
	W.goals = { stubs.handle({ Name = "G0", isGoalSatisfied = 0 }),
	            stubs.handle({ Name = "G1", isGoalSatisfied = 1 }),
	            stubs.handle({ Name = "G2", isGoalSatisfied = 2 }),
	            stubs.handle({ Name = "G9", isGoalSatisfied = 9 }) }
	local H = boot(W)
	local want = { G0 = "failed", G1 = "complete", G2 = "incomplete", G9 = "unknown" }
	for i, name in ipairs({ "G0", "G1", "G2", "G9" }) do
		local r = call(W, H, i, "check", { kind = "goal", value = name .. "=" .. want[name] })
		eq(r.result.met, true, name)
		eq(r.result.detail, want[name], name .. " detail")
	end
	local goals = call(W, H, 9, "state", { ships = false, events = false }).result.goals
	eq(goals[2].status, "complete", "state G1")
	eq(goals[4].status, "unknown", "state G9")
end)

-- ---- channel ----------------------------------------------------------------------------------

test("commands_run_in_number_order_across_gaps", function(W)
	local H = boot(W)
	local seen = {}
	H.handlers.rec = function(_, seq) seen[#seen + 1] = seq return {} end
	send(W, 7, "rec")
	send(W, 3, "rec")
	send(W, 5, "rec")
	frames(H, 1)
	eq(table.concat(seen, ","), "3,5,7", "order")
	truthy(reply(W, 3) and reply(W, 5) and reply(W, 7), "three replies")
	eq(cache(W)["cmd-000003.json"], nil, "command file removed")
end)

test("a_command_runs_only_if_its_withdrawal_failed", function(W)
	-- channel.py withdraws a timed-out command by renaming it to .withdrawn and reports "it did
	-- not run" when that rename succeeds (QA finding SL-6). So the bridge must take a command by
	-- renaming it before reading it. Model the race: the caller's rename happens right after the
	-- bridge's first file operation on the command.
	local H = boot(W)
	local ran, withdrew, raced = false, false, false
	H.handlers.rec = function() ran = true return {} end
	send(W, 1, "rec")
	local name = "cmd-000001.json"
	local function caller_withdraws()
		if raced then return end
		raced = true
		if cache(W)[name] ~= nil then
			cache(W)[name .. ".withdrawn"], cache(W)[name] = cache(W)[name], nil
			withdrew = true
		end
	end
	local open, rename = cf.openFile, cf.renameFile
	cf.openFile = function(n, ...)
		local f = open(n, ...)
		if n == name then caller_withdraws() end
		return f
	end
	cf.renameFile = function(old, ...)
		local r = rename(old, ...)
		if old == name then caller_withdraws() end
		return r
	end
	frames(H, 1)
	truthy(raced, "the bridge touched the command")
	truthy(ran ~= withdrew, "exactly one side won (ran=" .. tostring(ran) .. ", withdrawn="
	       .. tostring(withdrew) .. ")")
end)

test("files_are_replaced_without_a_moment_of_absence", function(W)
	-- QA finding XK-6: the heartbeat must never be missing between two writes. rename replaces
	-- the target (cf_rename is rename(2)), so the bridge must not delete it first.
	local H = boot(W)
	frames(H, 1)
	truthy(cache(W)["ready.json"], "first heartbeat")
	local delete, deleted = cf.deleteFile, false
	cf.deleteFile = function(name, path)
		if name == "ready.json" then deleted = true end
		return delete(name, path)
	end
	frames(H, H.HEARTBEAT_EVERY * 2)
	eq(deleted, false, "ready.json deleted before being replaced")
	eq(heartbeat(W).frame, H.HEARTBEAT_EVERY * 2 + 1, "latest heartbeat")
	eq(cache(W)["ready.json.tmp"], nil, "temp file left")
end)

test("where_rename_cannot_replace_a_file_the_heartbeat_still_updates", function(W)
	-- Windows: the C library's rename() fails when the target exists, and cf_rename is that
	-- rename() (cfile.cpp). Seen on the first Windows session (2026-11-16): ready.json was
	-- written once and never again, so every later status read a stale heartbeat.
	local H = boot(W)
	local rename = cf.renameFile
	cf.renameFile = function(old, new, path)
		if cache(W)[new] ~= nil then return true end   -- refused ("true" is the engine's failure)
		return rename(old, new, path)
	end
	frames(H, H.HEARTBEAT_EVERY * 2 + 1)
	eq(heartbeat(W).frame, H.HEARTBEAT_EVERY * 2 + 1, "latest heartbeat")
	eq(cache(W)["ready.json.tmp"], nil, "temp file left")
end)

test("a_command_whose_claim_fails_is_not_run", function(W)
	-- If the bridge's rename does not take the file (the caller withdrew it first), the bridge
	-- must not read or run it.
	local H = boot(W)
	local ran = false
	H.handlers.rec = function() ran = true return {} end
	send(W, 1, "rec")
	cf.renameFile = function() return true end   -- engine-style failure: nothing moved
	frames(H, 1)
	eq(ran, false, "ran")
	eq(reply(W, 1), nil, "reply")
end)

test("replies_say_refused_or_script_error", function(W)
	cache(W)["allow_eval"] = ""
	local H = boot(W)
	eq(call(W, H, 1, "nope").kind, "refused", "unknown command")
	local r = call(W, H, 2, "lua", { code = "local t = nil return t.x" })
	eq(r.kind, "script_error", "runtime error in caller Lua")
	eq(call(W, H, 3, "lua", { code = "error('stop')" }).kind, "script_error", "error() in caller Lua")
	eq(call(W, H, 4, "lua", { code = "return (" }).kind, "script_error", "compile error")
end)

test("popup_log_is_bounded", function(W)
	local H = boot(W, { dismiss_popups = true })
	W.popup_text = "Warning"
	frames(H, H.POPUP_LOG_MAX + 5, true)
	eq(#H.popups, H.POPUP_LOG_MAX, "kept")
	local _, lines = string.gsub(cache(W)["popups.txt"], "\n", "")
	eq(lines, H.POPUP_LOG_MAX, "lines in popups.txt")
	eq(#W.submits, H.POPUP_LOG_MAX + 5, "every popup answered")
end)

-- ---- SF-1: hooks, heartbeat, stage switches ----------------------------------------------------

test("each_state_hook_is_guarded_and_retried_a_few_times", function(W)
	local H = boot(W)
	local a_calls, b_calls = 0, 0
	H.on_state("GS_STATE_MAIN_MENU", function() a_calls = a_calls + 1 local t = nil return t.x end)
	H.on_state("GS_STATE_MAIN_MENU", function() b_calls = b_calls + 1 end)
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 10)
	eq(b_calls, 1, "second hook ran once")
	eq(a_calls, H.HOOK_TRIES, "failing hook tries")
	eq(H.errors, H.HOOK_TRIES, "errors counted")
end)

test("heartbeat_is_written_even_when_the_frame_body_fails", function(W)
	local H = boot(W)
	cf.listFiles = function() local t = nil return t.x end
	frames(H, 1)
	local hb = heartbeat(W)
	truthy(hb, "ready.json")
	eq(hb.frame, 1, "frame")
	eq(H.errors, 1, "errors")
end)

test("stage_switches_report_pending_then_done", function(W)
	W.state = "GS_STATE_MAIN_MENU"
	local H = boot(W, { pilot_mode = "create", skip_command_briefing = true, skip_briefing = true })
	frames(H, 1)
	local hb = heartbeat(W)
	eq(hb.switches.pilot_mode, "pending", "pilot before")
	eq(hb.errors, 0, "errors")
	eq(hb.last_error, nil, "last_error")
	W.state = "GS_STATE_INITIAL_PLAYER_SELECT"
	frames(H, 1)
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 30)
	hb = heartbeat(W)
	eq(hb.switches.pilot_mode, "done", "pilot")
	eq(hb.switches.skip_command_briefing, "done", "command briefing")
	eq(hb.switches.skip_briefing, "done", "briefing")
end)

test("a_failed_stage_switch_is_reported_with_its_reason", function(W)
	ui.Briefing.commitToMission = function() return COMMIT_FAIL end
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	frames(H, 30)
	local hb = heartbeat(W)
	has(hb.switches.skip_briefing, "failed: ")
	eq(hb.errors, 1, "errors")
	has(hb.last_error, "skip_briefing")
end)

test("no_switches_still_heartbeat_an_empty_object", function(W)
	local H = boot(W)
	frames(H, 1)
	has(cache(W)["ready.json"], '"switches":{}')
end)

test("briefing_commit_does_not_count_dialog_frames", function(W)
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)                        -- state hook registers the commit timer
	frames(H, H.BRIEFING_COMMIT_FRAME + 5, true)
	eq(W.committed, nil, "committed during a popup")
	frames(H, H.BRIEFING_COMMIT_FRAME)
	eq(W.committed, true, "committed after it closed")
end)

-- ---- issue #60: the fiction viewer (shown before the command briefing) ---------------------------
-- The engine's Accept button (fiction_viewer_exit, missionui/fictionviewer.cpp) goes to the
-- command briefing, else the red alert screen, else the briefing; the skip must pick the same.

local function fiction_skip(W, cmd_brief, red_alert, switches)
	W.cmd_brief, W.red_alert = cmd_brief, red_alert
	local H = boot(W, switches or { skip_command_briefing = true })
	W.state = "GS_STATE_FICTION_VIEWER"
	frames(H, 3)              -- more than one frame: the hook must post once, not every frame
	return H
end

test("fiction_viewer_skip_goes_to_the_command_briefing_when_there_is_one", function(W)
	local H = fiction_skip(W, true, false)
	eq(#W.posted, 1, "posted once")
	eq(W.posted[1], "GS_EVENT_CMD_BRIEF", "event")
	eq(H.errors, 0, "errors")
	eq(H.switch_status.skip_command_briefing, "pending", "done is set by the command briefing's own skip")
end)

test("fiction_viewer_skip_prefers_the_command_briefing_over_red_alert", function(W)
	-- QA TA-3: fiction_viewer_exit asks about the command briefing first.
	fiction_skip(W, true, true)
	eq(#W.posted, 1, "posted once")
	eq(W.posted[1], "GS_EVENT_CMD_BRIEF", "event")
end)

test("fiction_viewer_skip_goes_to_the_red_alert_screen_without_a_command_briefing", function(W)
	local H = fiction_skip(W, false, true)
	eq(#W.posted, 1, "posted once")
	eq(W.posted[1], "GS_EVENT_RED_ALERT", "event")
	eq(H.switch_status.skip_command_briefing, "done", "no command briefing follows")
end)

test("fiction_viewer_skip_goes_to_the_briefing_otherwise", function(W)
	local H = fiction_skip(W, false, false)
	eq(#W.posted, 1, "posted once")
	eq(W.posted[1], "GS_EVENT_START_BRIEFING", "event")
	eq(H.switch_status.skip_command_briefing, "done", "no command briefing follows")
end)

test("fiction_viewer_is_left_up_without_skip_command_briefing", function(W)
	-- skip_briefing alone leaves the command briefing up (test_stages_engine); the fiction
	-- viewer comes before it, so it stays up too.
	fiction_skip(W, true, false, { skip_briefing = true })
	eq(#W.posted, 0, "nothing posted")
end)

test("fiction_viewer_skip_that_the_engine_refuses_is_reported", function(W)
	ba.postGameEvent = function() return false end
	local H = fiction_skip(W, false, false)
	has(H.switch_status.skip_command_briefing, "failed: postGameEvent GS_EVENT_START_BRIEFING")
	eq(H.errors, 1, "counted as a bridge error")
end)

test("fiction_viewer_skip_refused_on_the_way_to_the_command_briefing_is_reported", function(W)
	-- QA TA-5: the failure branch must come before the "done unless a command briefing follows"
	-- one, or a refused post toward the command briefing would stay "pending".
	ba.postGameEvent = function() return false end
	local H = fiction_skip(W, true, false)
	has(H.switch_status.skip_command_briefing, "failed: postGameEvent GS_EVENT_CMD_BRIEF")
end)

test("fiction_viewer_is_skipped_again_after_a_restart", function(W)
	-- QA TA-8: a restart enters the screen again; there must be no once-only latch.
	local H = fiction_skip(W, false, false)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	W.state = "GS_STATE_FICTION_VIEWER"
	frames(H, 1)
	eq(#W.posted, 2, "posted again on re-entry (QA FR-1)")
	eq(W.posted[2], "GS_EVENT_START_BRIEFING", "skipped again")
	eq(H.switch_status.skip_command_briefing, "done", "status")
end)

test("command_briefing_skip_goes_to_red_alert_for_a_red_alert_mission", function(W)
	-- QA CR-2: cmd_brief_exit (missionui/missioncmdbrief.cpp) posts GS_EVENT_RED_ALERT there.
	W.red_alert = true
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 3)
	eq(#W.posted, 1, "posted once")
	eq(W.posted[1], "GS_EVENT_RED_ALERT", "event")
	eq(H.switch_status.skip_command_briefing, "done", "status")
end)

test("command_briefing_skip_that_the_engine_refuses_is_reported", function(W)
	-- QA FR4-5
	ba.postGameEvent = function() return false end
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	has(H.switch_status.skip_command_briefing, "failed: postGameEvent GS_EVENT_START_BRIEFING")
	eq(H.errors, 1, "counted as a bridge error")
end)

test("command_briefing_is_left_up_without_skip_command_briefing", function(W)
	-- QA FR4-5
	W.red_alert = true
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	eq(#W.posted, 0, "nothing posted")
end)

test("command_briefing_skip_goes_to_the_briefing_for_any_other_mission", function(W)
	-- QA FR-4: the other branch of cmd_brief_exit.
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	eq(#W.posted, 1, "posted once")
	eq(W.posted[1], "GS_EVENT_START_BRIEFING", "event")
end)

test("red_alert_screen_skip_enters_the_game_with_skip_briefing", function(W)
	-- QA TA-7: the red alert screen's Continue posts GS_EVENT_ENTER_GAME (redalert.cpp).
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	eq(W.posted[#W.posted], "GS_EVENT_ENTER_GAME", "event")
	eq(H.switch_status.skip_briefing, "done", "status")
end)

test("red_alert_screen_is_left_up_without_skip_briefing", function(W)
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	eq(#W.posted, 0, "nothing posted")
end)

-- ---- SL-5 / SF-3 / SF-14: pilot, cancel, time, autopilot ---------------------------------------

test("a_throwing_pilot_tick_releases_the_latch_and_control", function(W)
	local H = boot(W)
	W.player.firePrimary = function() local t = nil return t.x end
	send(W, 1, "pilot", { primary = true, seconds = 5 })
	frames(H, 3)
	eq(W.control_mode, "NORMAL", "control mode")
	eq(H.piloting, false, "latch")
	local r = reply(W, 1)
	truthy(r, "a reply")
	eq(r.ok, false, "ok")
	eq(r.kind, "script_error", "kind")
	truthy(H.errors >= 1, "error counted")
	send(W, 2, "pilot", { seconds = 1 })
	frames(H, 1)
	eq(reply(W, 2), nil, "no refusal for a new pilot")
	eq(H.piloting, true, "a new pilot is flying")
end)

test("pilot_reports_completed_and_why_it_stopped", function(W)
	local H = boot(W)
	send(W, 1, "pilot", { seconds = 1 })
	frames(H, 2)
	W.mission_time = W.mission_time + 2
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.completed, true, "completed")
	eq(r.stopped_because, "time", "stopped_because")
	send(W, 2, "pilot", { seconds = 1 })
	frames(H, 1)
	W.player = { isValid = function() return false end }
	frames(H, 1)
	r = reply(W, 2).result
	eq(r.completed, false, "completed")
	eq(r.stopped_because, "player_dead", "stopped_because")
end)

-- A dead player whose ship the engine has deleted is a valid object of breed "Ghost", not a
-- ship: a state poll then read HitpointsMax off it and the engine aborted (Playing Judas batch,
-- 2026-10-15). The stub ghost is strict, so any ship-only read fails these tests.
test("state_with_a_ghost_player_reports_no_player", function(W)
	W.player = stubs.ghost()
	local H = boot(W)
	local r = call(W, H, 1, "state", { ships = false })
	eq(r.ok, true, "report ok")
	eq(r.result.player, nil, "player is null")
	eq(W.fatal, nil, "no ship-only read")
end)

test("pilot_refuses_and_stops_when_the_player_is_a_ghost", function(W)
	local H = boot(W)
	send(W, 1, "pilot", { seconds = 5, primary = true })   -- firePrimary is ship-only (QA TA-3)
	frames(H, 1)
	W.player = stubs.ghost()
	frames(H, 1)
	truthy(reply(W, 1), "a reply")
	eq(reply(W, 1).result.stopped_because, "player_dead", "stopped_because")
	local r = call(W, H, 2, "pilot", { seconds = 1 })
	eq(r.ok, false, "refused")
	eq(r.kind, "refused", "kind")
	truthy(string.find(r.error, "no player ship", 1, true), "error text")
	eq(W.fatal, nil, "no ship-only read")
end)

test("pilot_ends_at_a_frame_bound_when_mission_time_stops", function(W)
	local H = boot(W)
	send(W, 1, "pilot", { seconds = 1 })
	frames(H, 1)
	local bound = math.ceil((1 * 10 + 10) * H.PILOT_FPS_BOUND)
	frames(H, bound)
	local r = reply(W, 1)
	truthy(r, "a reply within the bound")
	eq(r.result.stopped_because, "frame_limit", "stopped_because")
	eq(W.control_mode, "NORMAL", "control mode")
end)

test("pilot_cancel_releases_a_running_flight", function(W)
	local H = boot(W)
	eq(call(W, H, 1, "pilot_cancel", { seq = 2 }).result.cancelled, false, "nothing to cancel")
	send(W, 2, "pilot", { seconds = 30 })
	frames(H, 2)
	eq(W.control_mode, "FULL", "flying")
	eq(call(W, H, 3, "control_mode").result.flight_seq, 2, "control_mode names the flight")
	eq(call(W, H, 4, "pilot_cancel", { seq = 2 }).result.cancelled, true, "cancelled")
	eq(W.control_mode, "NORMAL", "control mode")
	eq(H.piloting, false, "latch")
	eq(reply(W, 2).result.stopped_because, "cancelled", "flight's own reply")
	frames(H, 2)
	eq(#H.timers, 0, "timer gone")
end)

test("pilot_cancel_only_cancels_the_flight_it_names", function(W)
	-- R5 / Y-4: a late cancel for flight A must not stop flight B that started after A ended.
	local H = boot(W)
	send(W, 5, "pilot", { seconds = 30 })
	frames(H, 1)
	local r = call(W, H, 6, "pilot_cancel", { seq = 4 }).result
	eq(r.cancelled, false, "other seq")
	eq(r.reason, "no matching flight", "reason")
	eq(call(W, H, 7, "pilot_cancel", {}).result.cancelled, false, "no seq")
	eq(W.control_mode, "FULL", "still flying")
	eq(reply(W, 5), nil, "flight still running")
end)

test("a_flight_stops_as_paused_when_the_game_pauses", function(W)
	-- SL2-4: mission time stops while paused, so the flight must end then, not hold the controls.
	local H = boot(W)
	send(W, 1, "pilot", { seconds = 30 })
	frames(H, 2)
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	local r = reply(W, 1)
	truthy(r, "a reply")
	eq(r.result.stopped_because, "paused", "stopped_because")
	eq(r.result.completed, false, "completed")
	eq(W.control_mode, "NORMAL", "control mode")
	eq(H.piloting, false, "latch")
end)

test("a_flight_stops_as_paused_under_a_dialog", function(W)
	local H = boot(W)
	send(W, 1, "pilot", { seconds = 30 })
	frames(H, 2)
	frames(H, 1, true)
	eq(reply(W, 1).result.stopped_because, "paused", "stopped_because")
	eq(W.control_mode, "NORMAL", "control mode")
end)

test("the_poll_lists_only_command_files", function(W)
	-- R5 / SL2-8: replies nobody collected must not grow the per-frame scan.
	local H = boot(W)
	for i = 1, 20 do cache(W)[string.format("res-%06d.json", i)] = "{}" end
	frames(H, 2)
	truthy(#W.listed > 0, "listFiles called")
	for _, list in ipairs(W.listed) do
		for _, name in ipairs(list) do has(name, "cmd-", "listed name") end
	end
end)

test("pilot_is_refused_while_paused_or_under_a_dialog", function(W)
	local H = boot(W)
	W.state = "GS_STATE_GAME_PAUSED"
	has(call(W, H, 1, "pilot", { seconds = 1 }).error, "paused")
	W.state = "GS_STATE_GAME_PLAY"
	send(W, 2, "pilot", { seconds = 1 })
	frames(H, 1, true)
	has(reply(W, 2).error, "dialog")
	eq(W.control_mode, "NORMAL", "control mode")
end)

test("time_replies_with_values_read_back_after_the_change", function(W)
	local H = boot(W)
	send(W, 1, "time", { compression = 400 })
	frames(H, 1)
	eq(reply(W, 1), nil, "no reply on the same frame")
	W.mission_frametime, W.real_frametime = 0.08, 0.02
	frames(H, H.TIME_READBACK_FRAMES)
	local r = reply(W, 1).result
	eq(r.compression, 400, "read-back compression")
	eq(r.requested_compression, 400, "requested")
	eq(r.paused, false, "paused")
	eq(r.state, "GS_STATE_GAME_PLAY", "state")
	send(W, 2, "time", { pause = true })
	frames(H, 1)
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, H.TIME_READBACK_FRAMES)
	r = reply(W, 2).result
	eq(r.paused, true, "paused after")
	eq(r.compression, nil, "compression unreadable while paused")
end)

test("autopilot_reports_the_sexp_result", function(W)
	local H = boot(W)
	mn.runSEXP = function() return false end
	local r = call(W, H, 1, "autopilot", { on = true }).result
	eq(r.on, true, "on")
	eq(r.applied, false, "applied")
end)

-- ---- C4 / C5: clock and version ---------------------------------------------------------------

test("clock_reports_overall_and_mission_time", function(W)
	local H = boot(W)
	local r = call(W, H, 1, "clock").result
	eq(r.frametime_overall, 100, "overall")
	eq(r.mission_time, 10, "mission")
	W.in_mission = false
	eq(call(W, H, 2, "clock").result.mission_time, nil, "no mission")
end)

test("clock_counts_only_normal_gameplay_frames", function(W)
	-- profiling.csv has one row per gameplay frame flip; popups during gameplay run their own
	-- loop without the frame timer, and other states are not traced at all. So the counter that
	-- maps to CSV rows skips dialog frames and non-gameplay states.
	local H = boot(W)
	frames(H, 4)
	frames(H, 3, true)
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 2)
	W.state = "GS_STATE_GAME_PLAY"
	eq(call(W, H, 1, "clock").result.gameplay_frames, 5, "4 normal gameplay frames + the call's")
end)

test("version_comes_from_the_installed_version_file", function(W)
	W.files["data/text"]["fsoharness-version.txt"] = "abc123\n"
	local H = boot(W)
	eq(H.VERSION, "abc123", "VERSION")
	eq(call(W, H, 1, "bridge_info").result.version, "abc123", "bridge_info")
	W.files["data/text"]["fsoharness-version.txt"] = nil
	eq(boot(W).VERSION, "unknown", "missing file")
end)

test("a_version_file_in_data_scripts_is_invisible_like_in_the_engine", function(W)
	-- The engine indexes only .lua/.lc/.fnl under data/scripts (cfile.cpp:86); the first
	-- implementation put the .txt there and the real engine reported "unknown".
	W.files["data/scripts"]["fsoharness-version.txt"] = "abc123\n"
	eq(boot(W).VERSION, "unknown", "txt under data/scripts")
end)

-- ---- wave 2: frame guard, heartbeat cadence, switch end state, table wiring --------------------

test("a_failing_state_read_never_escapes_the_frame", function(W)
	-- CR2-7: everything H.frame does runs inside a pcall; an escaping error is an engine error.
	local H = boot(W)
	ba.getCurrentGameState = function() local t = nil return t.x end
	truthy(pcall(H.frame, false), "H.frame raised")
	truthy(H.errors >= 1, "error counted")
end)

test("heartbeat_is_written_at_least_every_second_at_low_frame_rates", function(W)
	-- SL2-3 / TA2-5: at 4 fps, 30 frames is 7.5 s, past the 5 s stale threshold.
	local H = boot(W)
	W.real_frametime = 0.25
	frames(H, 5)
	eq(heartbeat(W).frame, 5, "heartbeat after 1 s of frames")
	frames(H, 4)
	eq(heartbeat(W).frame, 9, "and the next one")
end)

test("switches_never_shown_read_not_shown_once_in_gameplay", function(W)
	-- CR2-9: a switch whose screen the run never visited must not stay "pending" forever.
	W.state = "GS_STATE_MAIN_MENU"
	local H = boot(W, { pilot_mode = "create", skip_command_briefing = true, skip_briefing = true })
	frames(H, 1)
	W.state = "GS_STATE_INITIAL_PLAYER_SELECT"
	frames(H, 1)
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 1)
	eq(H.switch_status.pilot_mode, "done", "visited")
	eq(H.switch_status.skip_command_briefing, "not shown", "command briefing")
	eq(H.switch_status.skip_briefing, "not shown", "briefing")
end)

test("every_bridge_function_the_table_calls_exists", function(W)
	-- TA2-8: the .tbm wires engine hooks to FsoHarness.<name>; a renamed function would only
	-- fail inside the engine.
	local tbm = string.gsub(BRIDGE, "scripts/fsoharness%.lua$", "tables/fsoharness-sct.tbm")
	local f = io.open(tbm, "r")
	truthy(f, "open " .. tbm)
	local text = f:read("*a")
	f:close()
	local H = boot(W)
	local n = 0
	for name in string.gmatch(text, "FsoHarness%.([%w_]+)") do
		n = n + 1
		eq(type(H[name]), "function", "FsoHarness." .. name)
	end
	truthy(n >= 3, "references found (" .. n .. ")")
end)

-- ---- collision alerts and telemetry ---------------------------------------------------------

-- A strict {x, y, z} vector: reading any other field is fatal, as on an engine vector (QA CR-6).
local function vec(x, y, z) return stubs.handle({ x = x, y = y, z = z }) end

-- A ship that can fly and be hit: signature, axes, physics and a target, as the new code reads.
-- Orientation and Physics are strict handles, so a misspelled field fails the test (QA CR-6).
-- Default axes are the world axes; `axes` = {r, u, f} vectors overrides them.
local function flyer(name, sig, extra, axes)
	axes = axes or { vec(1, 0, 0), vec(0, 1, 0), vec(0, 0, 1) }
	local e = {
		getSignature = function() return sig end,
		Orientation = stubs.handle({ getRvec = function() return axes[1] end,
		                             getUvec = function() return axes[2] end,
		                             getFvec = function() return axes[3] end }),
		Physics = stubs.handle({ Velocity = vec(0, 0, 50),
		                         RotationalVelocity = vec(0, 0, 0),
		                         RotationalVelocityMax = vec(2, 2, 2) }),
		Position = vec(0, 0, 0), HitpointsLeft = 75, HitpointsMax = 100,
	}
	for k, v in pairs(extra or {}) do e[k] = v end
	return stubs.ship(name, e)
end

-- Run the collision hook once with hook variables `hv` (the engine sets them per call).
local function collide(H, hv)
	stubs.world.hv = hv
	H.ship_collision()
	stubs.world.hv = nil
end

-- One player-vs-`other` contact in the current simulation frame, as the engine reports it: twice,
-- with Ship and ShipB swapped.
local function contact(H, W, other, hitpos)
	local p = hitpos or vec(0, 0, 5)
	collide(H, { Ship = W.player, ShipB = other, Hitpos = p })
	collide(H, { Ship = other, ShipB = W.player, Hitpos = p })
end

test("collision_ignores_weapons_beams_and_other_ships", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local iota, leo = flyer("Iota", 2), flyer("Leo", 3)
	collide(H, { Ship = W.player, ShipB = iota, Weapon = iota })
	collide(H, { Ship = W.player, ShipB = iota, Beam = iota })
	collide(H, { Ship = leo, ShipB = iota })
	eq(H.collisions_total, 0, "ignored contacts")
	eq(H.last_collision, nil, "no record")
end)

test("collision_counts_contact_starts_not_contact_frames", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local iota, leo = flyer("Iota", 2), flyer("Leo", 3)
	contact(H, W, iota)
	eq(H.collisions_total, 1, "first contact, reported twice")
	eq(H.last_collision.new, true, "new")
	for _ = 1, 5 do frames(H, 1); contact(H, W, iota) end   -- grinding along the hull
	eq(H.collisions_total, 1, "continuing contact is one contact")
	eq(H.last_collision.new, false, "ongoing")
	contact(H, W, leo)                                       -- a second ship, same frame
	eq(H.collisions_total, 2, "a different object counts")
	frames(H, 2)                                             -- a contact-free frame
	contact(H, W, iota)
	eq(H.collisions_total, 3, "touching again after a gap counts")
end)

test("collision_direction_is_in_the_ships_own_axes", function(W)
	local H = boot(W)
	-- Nose along world +x, right along world -z, up along world +y (QA TA-1).
	W.player = flyer("Alpha 1", 1, nil, { vec(0, 0, -1), vec(0, 1, 0), vec(1, 0, 0) })
	contact(H, W, flyer("Iota", 2), vec(5, 0, 0))
	local d = H.last_collision.direction
	eq(d.forward, 1, "ahead"); eq(d.right, 0, "right"); eq(d.up, 0, "up")
	frames(H, 2)
	contact(H, W, flyer("Leo", 3), vec(0, -6, 1))
	d = H.last_collision.direction
	eq(d.up, -0.99, "below"); eq(d.forward, 0, "forward"); eq(d.right, -0.16, "left")
end)

test("collision_record_fields", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1, { HitpointsMax = 200, HitpointsLeft = 75 })
	rawset(W.player.Physics, "Velocity", vec(1, 1, 1))
	W.mission_time = 12.345
	contact(H, W, flyer("Iota", 2))
	local c = H.last_collision
	eq(c.hull_pct, 37.5, "hull %"); eq(c.speed, 1.73, "speed"); eq(c.other, "Iota", "other")
	eq(c.other_kind, "ship", "kind"); eq(c.mission, "sm1-01", "mission")
	eq(c.mission_time, 12.35, "time"); eq(c.count, 1, "count")
end)

test("collision_kinds_without_a_ship", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local cases = { { "Debris", "debris" }, { "Asteroid", "asteroid" } }
	for i, case in ipairs(cases) do
		frames(H, 2)
		local obj = stubs.handle({ Name = "x", getSignature = function() return 100 + i end })
		collide(H, { Ship = W.player, [case[1]] = obj, Hitpos = vec(1, 0, 0) })
		eq(H.last_collision.other_kind, case[2], case[1])
		eq(H.last_collision.other, json.null, case[1] .. " has no ship name")
		eq(H.collisions_total, i, case[1] .. " counted")
	end
	-- Two asteroids, one after the other with no gap: two contacts (cross-family XFA-1).
	frames(H, 2)
	local rock = function(sig) return stubs.handle({ Name = "r", getSignature = function() return sig end }) end
	collide(H, { Ship = W.player, Asteroid = rock(7), Hitpos = vec(1, 0, 0) })
	frames(H, 1)
	collide(H, { Ship = W.player, Asteroid = rock(8), Hitpos = vec(1, 0, 0) })
	eq(H.collisions_total, 4, "a second asteroid is a new contact")
	frames(H, 1)
	collide(H, { Ship = W.player, Asteroid = rock(8), Hitpos = vec(1, 0, 0) })
	eq(H.collisions_total, 4, "the same asteroid next frame is the same contact")
	-- The rammed ship destroyed in this frame: an invalid handle, no other variable set.
	frames(H, 2)
	local dead = flyer("Gone", 9)
	dead.isValid = function() return false end
	collide(H, { Ship = W.player, ShipB = dead, Hitpos = vec(1, 0, 0) })
	eq(H.last_collision.other_kind, "unknown", "invalid ship")
	-- No hit position (no engine call site does this): null direction, never an invented one.
	frames(H, 2)
	collide(H, { Ship = W.player, ShipB = flyer("Iota", 2) })
	eq(H.last_collision.direction, json.null, "no direction")
	frames(H, 2)
	collide(H, { Ship = W.player, ShipB = flyer("Leo", 3), Hitpos = vec(0, 0, 0) })
	eq(H.last_collision.direction, json.null, "contact at our own position has no direction")
end)

test("a_pause_or_dialog_does_not_turn_one_contact_into_two", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local iota = flyer("Iota", 2)
	contact(H, W, iota)
	frames(H, 3, true)                                       -- dialog frames: no simulation
	W.state = "GS_STATE_GAME_PAUSED"; frames(H, 3); W.state = "GS_STATE_GAME_PLAY"
	eq(H.touching(), true, "still touching across the pause (cross-family XFA-4)")
	frames(H, 1)
	contact(H, W, iota)                                      -- the same contact, resumed
	eq(H.collisions_total, 1, "no new contact after the pause")
end)

test("state_shows_a_contact_from_this_very_frame_at_a_fractional_time", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	W.mission_time = 12.345                                  -- stored rounded up to 12.35
	frames(H, 1)
	contact(H, W, flyer("Iota", 2))
	local p = call(W, H, 1, "state", { ships = false, goals = false, events = false }).result.player
	eq(p.collision.other, "Iota", "shown (cross-family XFA-6)")
end)

test("a_failed_collision_record_changes_nothing", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local iota = flyer("Iota", 2)
	rawset(W.player.Physics, "Velocity", "not a vector")   -- a plain Lua error, not a field read
	collide(H, { Ship = W.player, ShipB = iota, Hitpos = vec(0, 0, 5) })
	eq(H.collisions_total, 0, "count unchanged (QA SF-1)")
	eq(H.last_collision, nil, "no record")
	eq(H.collision_errors, 1, "error counted (QA SF-3)")
	truthy(H.collision_last_error, "error kept")
	rawset(W.player.Physics, "Velocity", vec(0, 0, 50))
	collide(H, { Ship = iota, ShipB = W.player, Hitpos = vec(0, 0, 5) })   -- the swapped call
	eq(H.collisions_total, 1, "the swapped call counts it once")
	local p = call(W, H, 1, "state", { ships = false, goals = false, events = false }).result.player
	eq(p.collision_errors, 1, "state shows the error count")
	local d = call(W, H, 2, "check", { kind = "collision", value = -1 }).result.detail
	eq(d.errors, 1, "check shows it"); truthy(d.last_error, "check shows the message")
end)

test("pilot_stops_on_a_new_contact_with_its_direction", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	send(W, 1, "pilot", { seconds = 30, forward = 1 })
	frames(H, 2)
	contact(H, W, flyer("Iota", 2), vec(0, 0, 5))
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "collision", "stopped_because")
	eq(r.collision.direction.forward, 1, "direction")
	eq(r.collisions, 1, "contacts during the flight"); eq(r.touching, true, "still touching")
	eq(H.piloting, false, "latch released"); eq(W.control_mode, "NORMAL", "control handed back")
end)

test("pilot_reports_the_new_contact_not_one_still_grinding", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local iota, leo = flyer("Iota", 2), flyer("Leo", 3)
	contact(H, W, iota); frames(H, 1); contact(H, W, iota)   -- grinding Iota
	send(W, 1, "pilot", { seconds = 30 })
	frames(H, 1)
	contact(H, W, leo, vec(-5, 0, 0))                        -- Leo hits, from the left
	contact(H, W, iota)                                      -- Iota still grinding, recorded last
	eq(H.last_collision.other, "Iota", "the latest record is the ongoing grind")
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.collision.other, "Leo", "the new contact (cross-family XFK-3)")
	eq(r.collision.direction.right, -1, "its direction")
	eq(call(W, H, 2, "check", { kind = "collision", value = -1 }).result.detail.last.other, "Leo",
	   "check reports it too")
end)

test("an_escape_flight_flies_through_continuing_contact", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local iota = flyer("Iota", 2)
	contact(H, W, iota); frames(H, 1); contact(H, W, iota)   -- grinding before the flight
	send(W, 1, "pilot", { seconds = 30, forward = -1 })
	frames(H, 1)                                             -- the flight starts mid-contact
	for _ = 1, 4 do contact(H, W, iota); frames(H, 1) end    -- still grinding (QA SLA-1 / CR-1)
	eq(reply(W, 1), nil, "kept flying through the old contact")
	frames(H, 1)                                             -- broke free for a frame
	contact(H, W, iota)                                      -- then touched again: new
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "collision", "a new contact stops it")
end)

test("a_flight_after_an_earlier_contact_is_not_stopped_by_it", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	contact(H, W, flyer("Iota", 2))
	frames(H, 3)                                             -- contact over (QA TA-2)
	send(W, 1, "pilot", { seconds = 0.1 })
	frames(H, 1)
	W.mission_time = W.mission_time + 1
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "time", "stopped by time"); eq(r.collisions, 0, "no new contacts")
	eq(r.collision, nil, "no contact reported (null)"); eq(r.touching, false, "not touching")
end)

test("pilot_can_keep_flying_through_contacts_and_still_report_them", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	send(W, 1, "pilot", { seconds = 1, stop_on_collision = false })
	frames(H, 2)
	contact(H, W, flyer("Iota", 2))
	frames(H, 2)
	eq(reply(W, 1), nil, "still flying")
	W.mission_time = W.mission_time + 2
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "time", "ended by time")
	eq(r.collisions, 1, "the contact is reported (QA CR-5)"); eq(r.collision.other, "Iota", "which")
end)

test("a_contact_that_kills_the_player_reports_player_dead", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	send(W, 1, "pilot", { seconds = 30 })
	frames(H, 1)
	contact(H, W, flyer("Iota", 2))
	W.player.isValid = function() return false end
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "player_dead", "death before contact (QA CR-11)")
end)

test("a_contact_on_the_last_tick_is_reported_as_collision", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	send(W, 1, "pilot", { seconds = 0.1 })
	frames(H, 1)
	contact(H, W, flyer("Iota", 2))
	W.mission_time = W.mission_time + 1
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "collision", "collision wins the tie")
end)

test("state_shows_contact_and_touching_for_this_run_only", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local args = { ships = false, goals = false, events = false }
	frames(H, 1)
	contact(H, W, flyer("Iota", 2), vec(1, 0, 0))
	local p = call(W, H, 1, "state", args).result.player
	eq(p.collision.other, "Iota", "shown"); eq(p.collisions_total, 1, "total")
	eq(p.touching, true, "touching")
	p = call(W, H, 2, "state", args).result.player
	eq(p.touching, false, "a contact-free frame")
	W.mission_time = 10 + H.COLLISION_SHOW_SEC               -- the contact was at t = 10
	eq(call(W, H, 3, "state", args).result.player.collision.other, "Iota", "shown at the limit")
	W.mission_time = 10 + H.COLLISION_SHOW_SEC + 0.5
	eq(call(W, H, 4, "state", args).result.player.collision, nil, "expired (null)")
	W.mission_time = 1                                       -- the same mission restarted
	frames(H, 1)
	W.mission_time = 11
	eq(call(W, H, 5, "state", args).result.player.collision, nil, "previous run hidden (QA SLA-3)")
end)

test("check_collision_is_met_past_the_callers_baseline", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	local r = call(W, H, 1, "check", { kind = "collision", value = -1 }).result
	eq(r.met, true, "baseline query"); eq(r.detail.total, 0, "total"); eq(r.detail.errors, 0, "errors")
	eq(call(W, H, 2, "check", { kind = "collision", value = 0 }).result.met, false, "not yet")
	contact(H, W, flyer("Iota", 2))
	r = call(W, H, 3, "check", { kind = "collision", value = 0 }).result
	eq(r.met, true, "met"); eq(r.detail.last.other, "Iota", "detail")
end)

-- Run `n` gameplay frames, each at mission time t0 + i*dt, calling `each(i)` before each one.
local function timed_frames(H, W, n, t0, dt, each)
	for i = 0, n - 1 do
		W.mission_time = t0 + i * dt
		if each then each(i) end
		frames(H, 1)
	end
end

test("telemetry_records_nothing_while_off", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	frames(H, 5)
	eq(H.telem.n, 0, "rows while off")
	local r = call(W, H, 1, "telemetry", { action = "read" }).result
	eq(r.rows, 0, "read while off"); eq(r.on, false, "off"); eq(r.summary, nil, "no summary")
	eq(heartbeat(W).telemetry_on, false, "heartbeat says off")
end)

-- The ghost case for telemetry (QA CR-1 / TA-1, found in review, not seen live): telem_record
-- would read Target and HitpointsMax off a dead player's ghost, the same abort as the state report.
test("telemetry_skips_a_ghost_player_and_stays_on", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 3, 10, 1)
	local rows = H.telem.n
	truthy(rows > 0, "rows while alive")
	W.player = stubs.ghost()
	timed_frames(H, W, 3, 20, 1)
	eq(H.telem.n, rows, "no rows for a ghost")
	eq(H.telem.on, true, "still on")
	eq(W.fatal, nil, "no ship-only read")
end)

test("telemetry_read_window_and_downsampling", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 20, 21, 1)                            -- rows at t = 21 .. 40
	H.telem.on = false               -- freeze: a read frame would add a row at an unchanged time
	local r = call(W, H, 2, "telemetry", { action = "read", seconds = 5, hz = 10 }).result
	eq(r.summary.frames, 6, "rows from t=35 to 40 (QA TA-4)")
	eq(r.samples[1][1], 35, "oldest row in the window"); eq(#r.samples, 6, "every row at 10 Hz")
	call(W, H, 3, "telemetry", { action = "on" })
	timed_frames(H, W, 17, 50, 0.125)                        -- t = 50 .. 52, exact in binary
	H.telem.on = false
	r = call(W, H, 4, "telemetry", { action = "read", seconds = 120, hz = 2 }).result
	eq(#r.samples, 5, "2 Hz over 2 s: 50, 50.5, 51, 51.5, 52")
	eq(r.samples[2][1], 50.5, "second sample")
	eq(r.summary.fps, 8, "16 intervals over 2 s (QA CR-3)")
end)

-- Issue #97: every frame near an event, though a plain read samples at 10 Hz at most.
test("telemetry_around_an_event_returns_every_frame_near_it", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 65, 10, 0.03125)                     -- 32 a second: t = 10 .. 12
	H.telem.on = false
	W.mission_time = 11
	H.log_event("death", { ship = "Beta 1" })
	local first = H.evlog.next - 1
	W.mission_time = 11.5
	H.log_event("death", { ship = "Beta 2" })
	W.mission_time = 12
	local r = call(W, H, 2, "telemetry", { action = "read", around = "death", seconds = 0.25 }).result
	eq(r.event.ship, "Beta 2", "the newest of the kind")
	eq(#r.samples, 17, "8 before, the frame itself, 8 after"); eq(r.rows_left_out, 0, "all")
	eq(r.samples[1][1], 11.25, "from"); eq(r.samples[17][1], 11.75, "to")
	eq(r.samples[2][1], 11.2813, "times are not rounded to 0.01 s"); eq(r.summary.frames, 17, "summary")
	-- by number (text, as the command line sends it)
	r = call(W, H, 3, "telemetry", { action = "read", around = tostring(first) }).result
	eq(r.event.ship, "Beta 1", "that record"); eq(#r.samples, 33, "0.5 s each side by default")
	-- more frames than a reply holds: the nearest ones
	H.TELEM_AROUND_ROWS = 10
	r = call(W, H, 4, "telemetry", { action = "read", around = tostring(first) }).result
	eq(#r.samples, 10, "capped"); eq(r.rows_left_out, 23, "and says so")
	eq(r.samples[6][1], 11, "the event's own frame is among them")
	-- the usual read, right after the event: its frame is the newest, so the cut takes earlier ones
	W.mission_time = 12
	H.log_event("subsystem", { ship = "Beta 3" })
	r = call(W, H, 8, "telemetry", { action = "read", around = "subsystem" }).result
	eq(#r.samples, 10, "a full reply"); eq(r.samples[10][1], 12, "up to the event")
	eq(r.rows_left_out, 7, "17 rows in the window")
	-- just after the newest row: that row is the nearest
	W.mission_time = 12.25
	H.log_event("depart", { ship = "Beta 3" })
	r = call(W, H, 9, "telemetry", { action = "read", around = "depart" }).result
	eq(#r.samples, 9, "11.75 .. 12"); eq(r.samples[9][1], 12, "the newest")
	-- an event no row is near
	W.mission_time = 20
	H.log_event("message", { name = "G" })
	r = call(W, H, 5, "telemetry", { action = "read", around = "message" }).result
	eq(#r.samples, 0, "no rows"); eq(r.event.name, "G", "still names the event")
	eq(r.first_row_t, 10, "what is held: from"); eq(r.last_row_t, 12, "to")
	has(call(W, H, 6, "telemetry", { action = "read", around = "arrive" }).error,
	    "no event arrive in the log for this mission run", "none of the kind")
	-- an earlier run's events are not this run's
	H.log_event("mission", { name = "m" })
	has(call(W, H, 7, "telemetry", { action = "read", around = "death" }).error,
	    "no event death", "stops at the run's start")
	has(call(W, H, 10, "telemetry", { action = "read", around = tostring(first) }).error,
	    "no event " .. first, "nor by an earlier run's number")
end)

-- Issue #97 QA CR-1, CR-3, CR-4: `t` of these records is not when the thing happened.
test("telemetry_around_refuses_records_written_after_the_fact", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	for i, k in ipairs({ "damage", "goal", "event", "state", "banana" }) do
		H.log_event(k, {})
		has(call(W, H, 1 + i, "telemetry", { action = "read", around = k }).error, "not " .. k)
	end
	H.log_event("damage", {})
	local n = H.evlog.next - 1
	has(call(W, H, 7, "telemetry", { action = "read", around = tostring(n) }).error,
	    "record " .. n .. " is of kind damage", "by number too")
	H.log_event("death", { ship = "Beta 1" })
	H.evlog.buf[H.evlog.next - 1].t = json.null
	has(call(W, H, 8, "telemetry", { action = "read", around = "death" }).error, "has no mission time")
	-- every kind it says it takes
	for _, k in ipairs({ "collision", "death", "player_lethal_hit", "arrive", "depart", "subsystem",
	                     "message", "hud" }) do
		H.log_event(k, {})
		eq(call(W, H, 10, "telemetry", { action = "read", around = k }).result.event.k, k, "takes it")
	end
	has(call(W, H, 11, "telemetry", { action = "read", around = "0" }).error, "no event 0 in the log")
	H.evlog.first = 5
	has(call(W, H, 9, "telemetry", { action = "read", around = "3" }).error, "3 is no longer kept")
end)

-- The case of issue #97 whole: a collision through the hook while recording, on a wrapped ring.
test("telemetry_around_a_collision_has_the_impact_frame_on_a_wrapped_ring", function(W)
	local H = boot(W)
	H.TELEM_CAP = 20
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 30, 10, 0.125, function(i)            -- t = 10 .. 13.625; 11.25 on are kept
		if i == 24 then contact(H, W, flyer("Beta 1", 2)) end -- t = 13
	end)
	H.telem.on = false
	local r = call(W, H, 2, "telemetry", { action = "read", around = "collision", seconds = 0.25 }).result
	eq(r.event.other, "Beta 1", "the contact"); eq(r.event.t, 13, "when")
	eq(#r.samples, 5, "2 before, the impact, 2 after"); eq(r.samples[3][1], 13, "the impact frame")
	eq(r.first_row_t, 11.25, "earlier rows were overwritten")
end)

test("telemetry_summary_values", function(W)
	local H = boot(W)
	local tgt = stubs.handle({ Position = vec(0, 0, 100) })
	W.player = flyer("Alpha 1", 1, { Target = tgt })
	H.telem.on = true
	local aims = { 2, 4, 2, 4 }
	local iota = flyer("Iota", 2)
	for i = 0, 3 do
		W.mission_time = 30 + i * 0.1
		local a = math.rad(aims[i + 1])
		rawset(tgt, "Position", vec(100 * math.sin(a), 0, 100 * math.cos(a)))
		rawset(W.player.Physics, "RotationalVelocity",
		       vec((i % 2 == 0) and 0.08 or -0.08, (i % 2 == 0) and 0.6 or -0.6, 1.6))
		rawset(W.player.Physics, "Velocity", vec(0, 0, 10 * (i + 1)))
		if i == 2 then contact(H, W, iota) end
		frames(H, 1)
	end
	H.telem.on = false                                       -- freeze the rows before reading
	local s = call(W, H, 1, "telemetry", { action = "read", seconds = 120, hz = 10 }).result.summary
	eq(s.frames, 4, "frames"); eq(s.seconds, 0.3, "seconds"); eq(s.fps, 10, "fps (N-1)/secs")
	eq(s.aim_err_deg.mean, 3, "aim mean"); eq(s.aim_err_deg.min, 2, "aim min")
	eq(s.aim_err_deg.max, 4, "aim max"); eq(s.aim_err_deg.within_3deg_pct, 50, "within 3 deg")
	eq(s.wiggle_per_sec.heading, 10, "3 heading flips at 0.3 of max over 0.3 s")
	eq(s.wiggle_per_sec.pitch, 0, "pitch below the 5% threshold")
	eq(s.wiggle_per_sec.bank, 0, "steady bank")
	eq(s.peak_rate, 0.8, "peak = bank at 0.8 of max"); eq(s.mean_speed, 25, "mean speed")
	eq(s.collisions, 1, "one contact in the window")
end)

test("telemetry_one_row_has_no_rate_figures", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	H.telem.on = true
	frames(H, 1)
	H.telem.on = false
	local r = call(W, H, 1, "telemetry", { action = "read" }).result
	eq(r.summary.frames, 1, "one row")
	eq(r.summary.fps, nil, "fps null (QA CR-3)"); eq(r.summary.wiggle_per_sec, nil, "wiggle null")
	eq(r.samples[1][9], -1, "aim column is -1 without a target")
	eq(r.summary.aim_err_deg, nil, "no aim summary without a target")
end)

test("telemetry_ring_cap_and_new_runs", function(W)
	local H = boot(W)
	H.TELEM_CAP = 5
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 12, 21, 1)                            -- t = 21 .. 32
	eq(H.telem.n, 5, "capped")
	H.telem.on = false
	local r = call(W, H, 2, "telemetry", { action = "read", seconds = 120, hz = 10 }).result
	eq(r.samples[1][1], 28, "oldest kept row after wrap"); eq(r.samples[5][1], 32, "newest")
	eq(r.last_row_t, 32, "last row time"); eq(r.cleared, 0, "never cleared")
	H.telem.on = true
	W.mission_time = 1                                       -- the same mission restarted
	frames(H, 1)
	eq(H.telem.n, 1, "a new run empties it")
	eq(H.telem.cleared, 1, "and counts it")
	has(H.events[#H.events], "telemetry cleared", "event logged (QA SLA-4)")
	W.mission_file = "sm1-02"; W.mission_time = 5            -- another mission, later clock
	frames(H, 1)
	eq(H.telem.n, 1, "another mission empties it too (QA SF-4)"); eq(H.telem.cleared, 2, "count")
	r = call(W, H, 3, "telemetry", { action = "clear" }).result
	eq(r.rows, 0, "clear")
end)

test("a_telemetry_error_switches_it_off_without_blocking_commands", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	send(W, 1, "pilot", { seconds = 1 })
	call(W, H, 2, "telemetry", { action = "on" })
	rawset(W.player.Physics, "RotationalVelocity", "broken")   -- a plain Lua error each frame
	frames(H, 1)
	eq(H.telem.on, false, "switched itself off")
	local r = call(W, H, 3, "telemetry", { action = "off" }).result
	truthy(r.error ~= nil, "off reports the error")
	r = call(W, H, 4, "telemetry", { action = "read" }).result
	truthy(r.error ~= nil, "read reports the error")
	has(H.events[#H.events], "telemetry switched off", "event logged")
	W.mission_time = W.mission_time + 2
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "time", "the flight kept ticking (QA SF-2)")
	rawset(W.player.Physics, "RotationalVelocity", vec(0, 0, 0))
	r = call(W, H, 5, "telemetry", { action = "on" }).result
	eq(r.on, true, "on again"); eq(r.error, nil, "error cleared (null)")
	local info = call(W, H, 6, "bridge_info", {}).result
	eq(info.telemetry_on, true, "bridge_info says on")
end)

test("telemetry_guards_neutral_values_and_skipped_frames", function(W)
	local H = boot(W)
	-- Target at our own position, and a ship that cannot turn on any axis (QA TA-9).
	W.player = flyer("Alpha 1", 1, { Target = stubs.handle({ Position = vec(0, 0, 0) }) })
	rawset(W.player.Physics, "RotationalVelocityMax", vec(0, 0, 0))
	rawset(W.player.Physics, "RotationalVelocity", vec(1, 1, 1))
	H.telem.on = true
	W.mission_time = 40; frames(H, 1)
	eq(H.telem.n, 1, "a row")
	local row = H.telem.buf[H.telem.head]
	eq(row[9], 0, "aim 0 at our own position"); eq(row[10], 0, "distance 0")
	eq(row[5], 0, "turn rate 0 when max is 0"); eq(row[7], 0, "bank rate 0")
	W.mission_time = 41; frames(H, 1, true)                   -- a dialog frame
	eq(H.telem.n, 1, "no row on dialog frames")
	W.player.isValid = function() return false end
	W.mission_time = 42; frames(H, 1)
	eq(H.telem.n, 1, "no row without a player ship")
	local r = call(W, H, 1, "telemetry", { action = "read" }).result
	eq(r.now, 42, "now"); eq(r.last_row_t, 40, "last row: the gap shows rows stopped")
	eq(call(W, H, 2, "telemetry", { action = "on" }).result.rows, 0, "on empties the ring")
end)

test("a_telemetry_error_after_rows_leaves_the_ring_intact", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 3, 60, 1)                             -- rows at 60, 61, 62
	local n = H.telem.n
	rawset(W.player, "HitpointsMax", "broken")               -- the row fails late, while built
	W.mission_time = 63; frames(H, 1)
	eq(H.telem.on, false, "switched off"); eq(H.telem.n, n, "row count unchanged")
	local r = call(W, H, 2, "telemetry", { action = "read", seconds = 120, hz = 10 }).result
	eq(r.last_row_t, 62, "newest row is the last good one (cross-family XFA-3)")
	eq(#r.samples, n, "every good row readable"); truthy(r.error ~= nil, "error reported")
	truthy(call(W, H, 3, "telemetry", { action = "off" }).result, "off answers")
end)

test("telemetry_off_rows_are_dropped_when_a_new_run_starts", function(W)
	local H = boot(W)
	W.player = flyer("Alpha 1", 1)
	call(W, H, 1, "telemetry", { action = "on" })
	timed_frames(H, W, 3, 70, 1)
	call(W, H, 2, "telemetry", { action = "off" })
	W.mission_time = 2; frames(H, 1)                         -- restart while recording is off
	local r = call(W, H, 3, "telemetry", { action = "read" }).result
	eq(r.rows, 0, "old run's rows not returned (cross-family XFA-5)"); eq(r.cleared, 1, "counted")
end)

test("telemetry_refuses_an_unknown_action", function(W)
	local H = boot(W)
	local r = call(W, H, 1, "telemetry", { action = "start" })
	eq(r.ok, false, "refused")
	has(r.error, "unknown telemetry action", "message")
end)

test("multiplayer_roles_create_a_multiplayer_pilot_and_post_the_join_events", function(W)
	-- Plan Task 6 / probe-results 21.1-21.2: a client needs a multiplayer pilot, the join-screen
	-- event from the main hall, and Accept on the start-game screen.
	W.state = "GS_STATE_INITIAL_PLAYER_SELECT"
	local H = boot(W, { pilot_mode = "create", pilot_name = "Alpha", pilot_multi = true,
	                    multi_role = "client" })
	frames(H, 1)
	eq(W.created[1], "Alpha", "created")
	eq(W.created_multi[1], true, "multi pilot")
	eq(W.selected_multi[1], true, "multi select")
	eq(H.switch_status.multi_join, "pending", "join pending")
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 1)
	eq(W.posted[#W.posted], "GS_EVENT_MULTI_JOIN_GAME", "join event")
	eq(H.switch_status.multi_join, "done", "join done")
	W.state = "GS_STATE_MULTI_START_GAME"
	frames(H, 1)
	eq(W.posted[#W.posted], "GS_EVENT_MULTI_HOST_SETUP", "accept event")
end)

test("single_player_sessions_still_create_single_player_pilots_and_never_join", function(W)
	W.state = "GS_STATE_INITIAL_PLAYER_SELECT"
	local H = boot(W, { pilot_mode = "create" })
	frames(H, 1)
	eq(W.created_multi[1], false, "single pilot")
	eq(H.switch_status.multi_join, nil, "no join switch")
	W.state = "GS_STATE_MAIN_MENU"
	local before = #W.posted
	frames(H, 1)
	eq(#W.posted, before, "nothing posted")
end)

test("dismiss_popups_leaves_the_joining_netgame_box_alone", function(W)
	-- probe-results 21.1: its only button is Cancel, which abandons the join.
	local H = boot(W, { dismiss_popups = true })
	W.state = "GS_STATE_MULTI_JOIN_GAME"
	W.popup_text = "Joining netgame"
	frames(H, 3, true)
	eq(#W.submits, 0, "the join box is not answered")
	-- a translated game shows its own text for the box (issue #105)
	local english = ba.XSTR
	ba.XSTR = function(text, id, t)
		return id == 1500 and t == false and "Trete Netzspiel bei" or english(text, id, t)
	end
	W.popup_text = "Trete Netzspiel bei"
	frames(H, 3, true)
	eq(#W.submits, 0, "nor is a translated one")
	W.popup_text = "Joining the game"               -- a build whose text differs (QA XFK-4)
	frames(H, 3, true)
	eq(#W.submits, 0, "nor one that only starts alike")
	ba.XSTR = function() return "" end              -- an empty translation matches nothing
	W.popup_text = "Some other box"
	frames(H, 1, true)
	eq(#W.submits, 1, "other boxes still are")
	eq(W.submits[1], 0, "with the first button")
end)

-- Issue #89: a client that carries the match's mission joins the standalone plainly (no
-- -almission, which made it start a game of its own) and, once the standalone has made it the
-- game's host, picks the mission on host setup and commits it. The stub's clock: 0.02 s a frame.
local function hosting(W, extra)
	W.state = "GS_STATE_MAIN_MENU"
	W.net_missions = { "Coop-1.fs2", "M-01.fs2", "M-02.fs2" }
	W.mp_status = "MULTIPLAYER_HOST"
	local sw = { multi_role = "client", multi_launch = true, multi_mission = "m-01.fs2" }
	for k, v in pairs(extra or {}) do sw[k] = v end
	return boot(W, sw)
end

local function on_host_setup(W, H, n)
	W.state = "GS_STATE_MULTI_HOST_SETUP"
	frames(H, n or 1)
end

test("a_standalones_mission_record_says_it_compares_no_event_states", function(W)
	-- its hooks log, but the comparing pass runs on gameplay frames, which a standalone never has
	local H = boot(W, { multi_role = "standalone", poll_events = true,
	                    hooks = { "On Mission About To End" } })
	W.mp_status = "MULTIPLAYER_MASTER"
	W.hv = {}; W.hooks_added["On Mission About To End"]()   -- a hook: a standalone has no frames
	eq(H.read_events(0, 100, { "mission" }).events[1].poll_events, false, "none compared")
end)

test("the_carrier_picks_waits_for_the_server_and_commits_once_the_list_has_settled", function(W)
	local H = hosting(W)
	eq(H.switch_status.multi_mission, "pending", "pending from the start")
	on_host_setup(W, H, 1)
	eq(W.mission_set, "M-01.fs2", "picked by file name, case ignored")
	eq(H.switch_status.multi_mission, "picking", "picking")
	frames(H, 30)
	eq(W.close_calls, nil, "no commit before the netgame names the pick")
	W.net_missions[4] = "M-03.fs2"                  -- one more list packet just arrived
	W.netgame_mission = "M-01.fs2"                  -- and the server's reply
	frames(H, 50)
	eq(W.close_calls, nil, "not before the lists have been still for HOST_SETUP_SETTLE_SEC")
	W.net_campaigns = { "Coop-Campaign.fc2" }       -- the campaign packet, always last
	frames(H, 90)
	eq(W.close_calls, nil, "a campaign packet restarts the wait too (it re-selects item 0)")
	frames(H, 20)
	eq(W.close_calls, 1, "committed once"); eq(W.committed_mission, "M-01.fs2", "our mission")
	frames(H, 105)
	eq(H.switch_status.multi_mission, "done", "done: on the sync screen with our mission named")
	W.state = "GS_STATE_MAIN_MENU"; frames(H, 1)
	W.state = "GS_STATE_MULTI_HOST_SETUP"; W.mission_set = nil; frames(H, 40)
	eq(W.mission_set, nil, "once: a second visit to host setup picks nothing")
end)

test("a_list_that_arrives_in_pieces_is_waited_for_and_a_late_packet_is_out_waited", function(W)
	-- the server sends the list in packets of about 25 (send_mission_items); each one re-selects
	-- item 0 and sends it to the standalone (multi_create_setup_list_data)
	local H = hosting(W)
	W.net_missions = { "Coop-1.fs2" }               -- the first packet, without ours
	on_host_setup(W, H, 40)
	eq(W.mission_set, nil, "nothing picked yet"); eq(H.switch_status.multi_mission, "picking", "waiting")
	W.net_missions = { "Coop-1.fs2", "M-01.fs2" }   -- the next packet
	frames(H, 1)
	eq(W.mission_set, "M-01.fs2", "picked when it is listed")
	W.netgame_mission = "Coop-1.fs2"                -- a later packet re-selected item 0
	W.net_missions = { "Coop-1.fs2", "M-01.fs2", "M-02.fs2" }
	frames(H, 60)
	eq(W.picks, 2, "picked again while the netgame names another mission")
	eq(W.close_calls, nil, "never committed while it named another")
	W.netgame_mission = "M-01.fs2"
	frames(H, 110)
	eq(W.committed_mission, "M-01.fs2", "committed ours")
end)

test("no_commit_while_a_player_is_still_joining_and_a_refused_commit_is_made_again", function(W)
	-- the engine refuses a commit while another player is joining (multi_create_accept_hit),
	-- and the game takes nobody once it has left forming
	local H = hosting(W)
	W.server_confirms = 0
	W.net_players = { "Ready To Enter Mission", "Joining" }
	on_host_setup(W, H, 150)
	eq(W.close_calls, nil, "held while a player is joining")
	eq(H.switch_status.multi_mission, "picking", "still picking")
	W.net_players = { "Ready To Enter Mission", "Joined" }
	W.commit_refused = true                         -- the first commit is refused all the same
	frames(H, 1)
	eq(W.close_calls, 1, "committed once nobody was joining")
	frames(H, 110)
	eq(W.close_calls, 2, "made again after HOST_RECOMMIT_SEC while host setup stays up")
	W.commit_refused = nil
	frames(H, 110)
	eq(W.close_calls, 3, "and again")
	frames(H, 105)
	eq(H.switch_status.multi_mission, "done", "then taken")
end)

test("a_mission_the_game_does_not_list_fails_by_name_after_the_wait", function(W)
	local H = hosting(W, { multi_mission = "Nowhere.fs2" })
	H.HOST_SETUP_WAIT_SEC = 0.2
	on_host_setup(W, H, 5)
	eq(H.switch_status.multi_mission, "picking", "not before the wait (the list may still grow)")
	frames(H, 10)
	eq(H.switch_status.multi_mission, "failed: Nowhere.fs2 is not among the 3 multiplayer missions "
		.. "this game lists", "says which and how many")
	eq(W.mission_set, nil, "nothing picked")
end)

test("a_mission_list_that_never_comes_fails_loudly", function(W)
	local H = hosting(W)
	H.HOST_SETUP_WAIT_SEC = 0.1
	W.net_missions = {}
	on_host_setup(W, H, 10)
	eq(H.switch_status.multi_mission, "failed: the server sent no mission list in 0.1 s", "says so")
end)

test("a_pick_the_server_never_confirms_fails_and_commits_nothing", function(W)
	local H = hosting(W)
	H.HOST_SETUP_WAIT_SEC, H.HOST_SETUP_REPICK_SEC = 0.5, 0.2
	on_host_setup(W, H, 30)
	has(H.switch_status.multi_mission, "failed: the server did not confirm M-01.fs2 in 0.5 s (picked ",
		"says so"); eq(W.close_calls, nil, "nothing committed")
end)

test("a_refused_setmission_fails_at_once", function(W)
	local H = hosting(W)
	W.set_mission_fails = true
	on_host_setup(W, H, 1)
	eq(H.switch_status.multi_mission, "failed: setMission(M-01.fs2) returned false", "says so")
end)

test("a_commit_the_engine_refuses_is_not_done_and_is_never_repeated_inside_its_popup", function(W)
	local H = hosting(W, { dismiss_popups = true })
	H.HOST_COMMIT_WAIT_SEC = 0.2
	W.server_confirms = 0
	W.commit_refused = true
	W.on_close = function()                         -- the refusal's popup runs dialog frames
		W.popup_text = "Please wait until all clients have finished joining"
		frames(H, 3, true)
	end
	on_host_setup(W, H, 102)                        -- the lists settle (2 s), then the commit
	eq(W.close_calls, 1, "the commit is not called again from the popup's frames")
	eq(H.switch_status.multi_mission, "committing", "not done while host setup is still up")
	frames(H, 15)
	has(H.switch_status.multi_mission, "failed: the engine did not take the commit of M-01.fs2: host "
		.. "setup is still up after 0.2 s and 1 commits (popups since: Please wait until all clients "
		.. "have finished joining", "says so, with the popup it answered")
	eq(W.close_calls, 1, "and never committed twice")
end)

-- Issues #90 and #108: hold host setup until the players are in, then lock the ships.
test("the_commit_waits_for_the_players_the_launch_asked_for", function(W)
	local H = hosting(W, { wait_for_players = 3 })
	W.server_confirms = 0
	W.net_players = { "Host Setup" }
	on_host_setup(W, H, 4000)                       -- 80 s: past the wait for list and server
	eq(H.switch_status.multi_mission, "picking", "still waiting"); eq(W.close_calls, nil, "held")
	W.net_players = { "Host Setup", "Joined" }
	frames(H, 200)
	eq(W.close_calls, nil, "two are not three")
	W.net_players = { "Host Setup", "Joined", "Joining" }
	frames(H, 200)
	eq(W.close_calls, nil, "the third is in but still joining")
	W.net_players[3] = "Joined"
	frames(H, 2)
	eq(W.close_calls, 1, "committed once all three are in")
	frames(H, 110)
	eq(H.switch_status.multi_mission, "done", "done")
	has(table.concat(H.events, "\n"), "multi mission: 2 of 3 players are in", "each arrival is said")
end)

test("a_commit_sent_late_in_the_wait_still_gets_its_answer", function(W)
	for _, taken in ipairs({ true, false }) do
		W.close_calls = nil
		local H = hosting(W, { wait_for_players = 2 })
		H.HOST_PLAYERS_WAIT_SEC, H.HOST_COMMIT_WAIT_SEC = 3, 6
		W.server_confirms, W.commit_refused = 0, true
		W.net_players = { "Host Setup", "Joined" }
		on_host_setup(W, H, 110)
		eq(W.close_calls, 1, "committed")
		W.net_players[2] = nil
		frames(H, 200)                              -- past the wait, within the commit's own time
		eq(H.switch_status.multi_mission, "picking", "not failed yet")
		if taken then W.state = "GS_STATE_MULTI_MISSION_SYNC" end
		frames(H, 300)
		eq(H.switch_status.multi_mission, taken and "done" or "failed: only 1 of 2 players are in "
			.. "after 3 s; an earlier commit was not taken", "as it went")
	end
end)

test("players_who_never_come_end_the_wait_by_name", function(W)
	local H = hosting(W, { wait_for_players = 2 })
	H.HOST_PLAYERS_WAIT_SEC = 0.5
	W.server_confirms = 0
	W.net_players = { "Host Setup" }
	on_host_setup(W, H, 40)
	eq(H.switch_status.multi_mission, "failed: only 1 of 2 players are in after 0.5 s; nothing was "
		.. "committed", "said"); eq(W.close_calls, nil, "no commit")
end)

test("a_build_without_the_player_list_refuses_to_wait_and_picks_when_not_asked_to", function(W)
	for _, n in ipairs({ 2, false }) do
		W.mission_set = nil
		local H = hosting(W, { wait_for_players = n or nil })
		ui.MultiGeneral.NetPlayers = nil
		on_host_setup(W, H, 5)
		if n then
			has(H.switch_status.multi_mission, "has no ui.MultiGeneral.NetPlayers", "said at once")
			eq(W.mission_set, nil, "nothing picked")
		else
			eq(H.switch_status.multi_mission, "picking", "no wait asked for: it goes on")
		end
	end
end)

test("a_player_who_comes_after_another_left_gets_the_whole_joining_wait", function(W)
	local H = hosting(W, { wait_for_players = 2 })
	W.server_confirms = 0
	W.net_players = { "Host Setup", "Joining" }
	on_host_setup(W, H, 20)
	W.net_players = { "Host Setup" }                -- dropped while joining
	frames(H, 4000)                                 -- 80 s, past HOST_SETUP_WAIT_SEC
	W.net_players = { "Host Setup", "Joining" }
	frames(H, 20)
	eq(H.switch_status.multi_mission, "picking", "the replacement is waited for")
	W.net_players[2] = "Joined"
	frames(H, 2)
	eq(W.close_calls, 1, "and the mission starts")
end)

test("a_commit_is_not_repeated_with_fewer_players_than_asked_for", function(W)
	local H = hosting(W, { wait_for_players = 3 })
	W.server_confirms, W.commit_refused = 0, true
	W.net_players = { "Host Setup", "Joined", "Joined" }
	on_host_setup(W, H, 110)
	eq(W.close_calls, 1, "refused once")
	W.net_players[3] = nil
	frames(H, 400)
	eq(W.close_calls, 1, "not repeated with two of three")
	eq(H.switch_status.multi_mission, "picking", "waiting again")
	W.commit_refused, W.net_players[3] = nil, "Joined"
	frames(H, 200)
	eq(W.close_calls, 2, "made with all three"); eq(H.switch_status.multi_mission, "done", "done")
end)

test("a_player_who_leaves_as_the_commit_is_taken_does_not_make_it_a_failure", function(W)
	-- a standalone answers the commit later: host setup is still up when the player drops, before
	-- and after the recount that precedes a repeated commit
	for _, wait in ipairs({ 1, 150 }) do
		W.close_calls = nil
		local H = hosting(W, { wait_for_players = 2 })
		W.server_confirms, W.commit_refused = 0, true
		W.net_players = { "Host Setup", "Joined" }
		on_host_setup(W, H, 110)
		eq(W.close_calls, 1, "committed")
		W.net_players[2] = nil; frames(H, wait)
		W.state = "GS_STATE_MULTI_MISSION_SYNC"; frames(H, 110)
		eq(H.switch_status.multi_mission, "done", "the mission is starting, and it says so: " .. wait)
		has(H.last_error, "multi mission: the game started with 1 of the 2 players", "short: " .. wait)
		eq(W.close_calls, 1, "once")
	end
end)

test("more_players_than_asked_for_are_enough", function(W)
	local H = hosting(W, { wait_for_players = 2 })
	W.server_confirms = 0
	W.net_players = { "Host Setup", "Joined", "Joined" }
	on_host_setup(W, H, 220)
	eq(H.switch_status.multi_mission, "done", "started")
end)

test("a_mission_with_fewer_seats_than_the_players_asked_for_fails_at_once", function(W)
	local H = hosting(W, { wait_for_players = 5 })
	W.mission_seats = { ["M-01.fs2"] = 4 }
	on_host_setup(W, H, 3)
	eq(H.switch_status.multi_mission, "failed: M-01.fs2 takes at most 4 players, fewer than the 5 "
		.. "to wait for", "named"); eq(W.mission_set, nil, "nothing picked")
end)

test("a_player_stuck_joining_a_waiting_game_ends_it_by_name", function(W)
	local H = hosting(W, { wait_for_players = 2 })
	H.HOST_SETUP_WAIT_SEC = 3
	W.server_confirms = 0
	W.net_players = { "Host Setup", "Joining" }
	on_host_setup(W, H, 200)
	eq(H.switch_status.multi_mission, "failed: a player was still joining 3 s after enough players "
		.. "were in; nothing was committed", "named")
end)

test("a_client_that_runs_its_own_game_does_not_pick", function(W)
	local H = hosting(W)                            -- issue #89's fault: a client as the master
	W.mp_status = "MULTIPLAYER_MASTER"
	on_host_setup(W, H, 5)
	has(H.switch_status.multi_mission, "is not the game's host (MULTIPLAYER_MASTER)", "said")
	eq(W.mission_set, nil, "nothing picked")
end)

test("a_pick_lost_after_a_long_wait_for_players_is_made_again", function(W)
	local H = hosting(W, { wait_for_players = 2 })
	W.server_confirms = 0
	W.net_players = { "Host Setup" }
	on_host_setup(W, H, 4000)                       -- 80 s of waiting
	W.netgame_mission = "Coop-1.fs2"
	frames(H, 2)
	eq(W.netgame_mission, "M-01.fs2", "picked again, not failed as late")
	eq(H.switch_status.multi_mission, "picking", "still waiting for the player")
end)

test("a_player_host_picks_the_mission_too_when_it_waits_and_must_be_the_master", function(W)
	local H = hosting(W, { multi_role = "host", wait_for_players = 2 })
	W.mp_status = "MULTIPLAYER_MASTER"
	W.server_confirms = 0
	W.net_players = { "Host Setup", "Joined" }
	on_host_setup(W, H, 220)
	eq(W.committed_mission, "M-01.fs2", "committed"); eq(H.switch_status.multi_mission, "done", "done")
end)

test("a_player_host_that_is_not_the_master_does_not_pick", function(W)
	local H = hosting(W, { multi_role = "host" })   -- the stub's part is MULTIPLAYER_HOST
	on_host_setup(W, H, 5)
	has(H.switch_status.multi_mission, "is not the game's host (MULTIPLAYER_HOST)", "said")
	eq(W.mission_set, nil, "nothing picked")
end)

local function briefing(W, players, status)
	W.state = "GS_STATE_MAIN_MENU"
	W.mp_status = status or "MULTIPLAYER_HOST"
	W.net_players = players
	local H = boot(W, { multi_role = "client", skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	return H
end

test("with_two_players_the_ships_are_locked_before_the_commit", function(W)
	local H = briefing(W, { "Briefing", "Briefing" })
	frames(H, 10)
	eq(W.lock_presses, 1, "locked once"); eq(W.commit_calls, 1, "one commit")
	eq(H.switch_status.skip_briefing, "done", "and it was taken")
end)

test("a_player_who_may_not_lock_waits_for_the_host_and_then_commits", function(W)
	local H = briefing(W, { "Briefing", "Briefing" }, "MULTIPLAYER_CLIENT")
	frames(H, 200)
	has(table.concat(H.events, "\n"), "waiting for the ships to be locked (2 players)", "said")
	eq(W.commit_calls, nil, "no commit before the lock")
	truthy(W.lock_presses <= 5, "pressed at most once a second")
	W.locked = true                                 -- the host's packet
	frames(H, 1)
	eq(W.commit_calls, 1, "commits"); eq(H.switch_status.skip_briefing, "done", "done")
end)

test("a_lock_that_is_late_is_said_once_and_still_used", function(W)
	-- never a commit without it: the engine's refusal opens a popup before it answers
	for _, c in ipairs({ { "MULTIPLAYER_CLIENT", "Briefing", "has not pressed Lock" },
	                     { "MULTIPLAYER_HOST", "Slot Ack", "a player is Slot Ack" } }) do
		W.locked, W.commit_calls = nil, nil
		local H = briefing(W, { "Briefing", c[2] }, c[1])
		H.BRIEFING_LOCK_SEC = 0.5
		frames(H, 200)
		eq(W.commit_calls, nil, "no commit: " .. c[2]); eq(H.errors, 1, "said once")
		has(H.last_error, "skip briefing: the ships are not locked after 0.5 s (" .. (c[3]:sub(1, 5)
			== "a pla" and c[3] or "the game's host, or this team's captain, " .. c[3]), "and why")
		if c[1] == "MULTIPLAYER_CLIENT" then W.locked = true else W.net_players[2] = "Briefing" end
		frames(H, 60)
		eq(W.commit_calls, 1, "committed when it comes")
		eq(H.switch_status.skip_briefing, "done", "done")
	end
end)

test("the_host_does_not_lock_while_a_player_is_not_on_a_briefing_screen", function(W)
	-- the lock packet crashes a machine that has not entered its briefing (reproduced 2026-12-21)
	local H = briefing(W, { "Briefing", "Slot Ack", "Briefing" })
	frames(H, 200)
	eq(W.lock_presses, nil, "not pressed"); eq(W.commit_calls, nil, "nor committed")
	for _, st in ipairs({ "Command Briefing", "Fiction Viewer", "Red Alert", "Ship Select",
	                      "Weapon Select", "Waiting" }) do
		W.locked, W.lock_presses = nil, nil
		H = briefing(W, { "Briefing", st })
		frames(H, 10)
		eq(W.lock_presses, 1, "pressed once the other is on: " .. st)
		eq(H.switch_status.skip_briefing, "done", "and committed: " .. st)
	end
	eq(W.crashed_player, nil, "nobody crashed")
end)

test("a_team_captain_who_is_not_the_host_locks_its_own_team", function(W)
	local H = briefing(W, { "Briefing", "Briefing" }, "MULTIPLAYER_CLIENT")
	W.captain = true
	frames(H, 10)
	eq(W.locked, true, "locked"); eq(H.switch_status.skip_briefing, "done", "committed")
end)

test("a_player_who_leaves_at_the_briefing_ends_the_wait_for_the_lock", function(W)
	local H = briefing(W, { "Briefing", "Slot Ack" })
	frames(H, 50)
	eq(W.commit_calls, nil, "waiting")
	W.net_players = { "Briefing" }
	frames(H, 1)
	eq(H.switch_status.skip_briefing, "done", "one player needs no lock")
end)

test("an_observer_is_not_a_player_who_needs_the_lock_or_fills_the_wait", function(W)
	W.observers = { [2] = true }
	local H = briefing(W, { "Briefing", "Briefing" })
	frames(H, 10)
	eq(W.lock_presses, nil, "one player and an observer"); eq(H.switch_status.skip_briefing, "done", "ok")
	H = hosting(W, { wait_for_players = 2 })
	W.server_confirms = 0
	W.net_players = { "Host Setup", "Joined" }
	on_host_setup(W, H, 300)
	eq(W.close_calls, nil, "the observer does not fill the place")
	W.net_players[3] = "Joined"
	frames(H, 2)
	eq(W.close_calls, 1, "a player does")
end)

test("an_observer_whose_state_is_never_updated_only_delays_the_lock", function(W)
	-- an observer's machine sends no state (multi.cpp): the host sees its last, "Slot Ack"
	W.observers = { [3] = true }
	local H = briefing(W, { "Briefing", "Slot Ack", "Slot Ack" })
	H.OBSERVER_GRACE_SEC = 1
	frames(H, 100)
	eq(W.lock_presses, nil, "a player is not there yet")
	W.net_players[2] = "Briefing"
	frames(H, 40)                                   -- 0.8 s
	eq(W.lock_presses, nil, "the observer gets its grace")
	frames(H, 20)
	eq(W.lock_presses, 1, "then the ships are locked"); eq(H.switch_status.skip_briefing, "done", "ok")
	has(table.concat(H.events, "\n"), "locked the ships (an observer is in the game", "and says so")
end)

test("the_observers_time_is_not_reported_as_a_missing_lock", function(W)
	W.observers = { [3] = true }
	local H = briefing(W, { "Briefing", "Slot Ack", "Slot Ack" })
	H.OBSERVER_GRACE_SEC, H.BRIEFING_LOCK_SEC = 2, 1
	frames(H, 30)                                   -- 0.6 s
	W.net_players[2] = "Briefing"
	frames(H, 60)                                   -- past the report's time, within the grace
	eq(H.last_error, nil, "nothing is wrong"); eq(W.lock_presses, nil, "still its time")
	frames(H, 60)
	eq(H.switch_status.skip_briefing, "done", "then locked and committed")
end)

test("a_briefing_left_while_waiting_for_the_lock_says_so", function(W)
	local H = briefing(W, { "Briefing", "Slot Ack" })
	frames(H, 20)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"; frames(H, 1)
	has(H.switch_status.skip_briefing, "left before the ships were locked", "not 'not shown'")
end)

test("an_engine_from_before_the_multiplayer_commit_never_has_its_lock_read", function(W)
	COMMIT_SUCCESS = nil                             -- Locked came in the same change
	local H = briefing(W, { "Briefing", "Briefing" })
	frames(H, 10)
	eq(W.lock_presses, nil, "not touched")
	has(H.switch_status.skip_briefing, "predates the multiplayer commit", "said")
end)

test("a_second_missions_briefing_waits_for_its_own_lock", function(W)
	local H = briefing(W, { "Briefing", "Briefing" })
	frames(H, 10)
	W.state = "GS_STATE_GAME_PLAY"; frames(H, 5)
	W.locked, W.net_players = nil, { "Briefing", "Slot Ack" }    -- cleared by the level's load
	W.state = "GS_STATE_BRIEFING"; frames(H, 20)
	eq(W.commit_calls, 1, "the second waits")
	eq(H.switch_status.skip_briefing, "pending", "and does not show the first one's done")
	W.net_players[2] = "Briefing"; frames(H, 60)
	eq(W.commit_calls, 2, "then commits"); eq(W.lock_presses, 2, "with a lock of its own")
end)

test("one_player_and_single_player_never_touch_the_lock", function(W)
	local H = briefing(W, { "Briefing" })
	frames(H, 10)
	eq(W.lock_presses, nil, "alone"); eq(H.switch_status.skip_briefing, "done", "committed")
	W.mp_status = "SINGLEPLAYER"; W.net_players = { "Briefing", "Briefing" }
	W.state = "GS_STATE_MAIN_MENU"; frames(H, 1); W.state = "GS_STATE_BRIEFING"; frames(H, 10)
	eq(W.lock_presses, nil, "nor in single player"); eq(W.commit_calls, 2, "committed again")
	eq(H.switch_status.skip_briefing, "done", "and taken")
end)

test("a_player_stuck_joining_ends_the_wait_by_name", function(W)
	local H = hosting(W)
	H.HOST_SETUP_WAIT_SEC = 0.5
	W.server_confirms = 0
	W.net_players = { "Ready To Enter Mission", "Joining" }
	on_host_setup(W, H, 40)
	eq(H.switch_status.multi_mission, "failed: a player was still joining 0.5 s after the server "
		.. "confirmed M-01.fs2; nothing was committed", "said"); eq(W.close_calls, nil, "no commit")
end)

test("done_waits_until_the_name_has_held_past_the_commit", function(W)
	local H = hosting(W)
	W.server_confirms = 0
	on_host_setup(W, H, 102)
	eq(W.close_calls, 1, "committed"); eq(H.switch_status.multi_mission, "committing", "not yet done")
	W.netgame_mission = "Coop-1.fs2"                -- a late list packet's re-selection
	frames(H, 2)
	has(H.switch_status.multi_mission, "failed: committed M-01.fs2, but the game is starting "
		.. "Coop-1.fs2 (a list packet that came after the commit", "caught, not done")
end)

test("a_refusal_with_no_popup_is_said_as_such", function(W)
	local H = hosting(W)
	H.HOST_COMMIT_WAIT_SEC = 0.2
	W.server_confirms = 0
	W.commit_refused = true
	on_host_setup(W, H, 130)
	has(H.switch_status.multi_mission, "(no popup: the engine's checks refused it silently)", "said")
end)

test("a_timer_added_while_a_popup_runs_inside_a_tick_is_kept", function(W)
	-- the popup's loop runs dialog frames, and so the timer pass, inside the commit (QA FR-4)
	local H = hosting(W)
	W.server_confirms = 0
	W.commit_refused = true
	W.on_close = function()
		frames(H, 1, true)                          -- a nested pass, if one ran, replaced H.timers
		H.timers[#H.timers + 1] = { tick = function() W.added_ticks = (W.added_ticks or 0) + 1 end }
		frames(H, 1, true)
	end
	on_host_setup(W, H, 105)
	eq(W.close_calls, 1, "one commit")
	frames(H, 5)
	truthy((W.added_ticks or 0) >= 5, "the timer added during the popup is still ticking")
	eq(H.in_dialog, false, "and the frame is not left marked as a dialog frame")
end)

test("a_commit_that_starts_another_mission_fails_by_name", function(W)
	-- FSO 2024-04-02..17: closeMultiHostSetup compared names the wrong way round
	local H = hosting(W)
	W.server_confirms = 0
	W.commit_starts = "Coop-1.fs2"
	on_host_setup(W, H, 110)
	has(H.switch_status.multi_mission, "failed: committed M-01.fs2, but the game is starting Coop-1.fs2",
		"says which")
end)

test("no_pick_or_commit_happens_on_a_dialog_frame", function(W)
	local H = hosting(W)
	W.net_missions = {}
	on_host_setup(W, H, 1)                          -- the hook has run and its timer waits
	W.net_missions = { "M-01.fs2" }
	frames(H, 5, true)
	eq(W.mission_set, nil, "nothing under a popup")
	frames(H, 1)
	eq(W.mission_set, "M-01.fs2", "picked on the first ordinary frame")
	W.netgame_mission = "M-01.fs2"
	frames(H, 150, true)
	eq(W.close_calls, nil, "nor committed under one")
end)

test("leaving_host_setup_before_the_commit_fails_by_name_and_does_not_retry", function(W)
	local H = hosting(W)
	W.net_missions = {}
	on_host_setup(W, H, 2)
	W.state = "GS_STATE_MAIN_MENU"; frames(H, 1)
	eq(H.switch_status.multi_mission, "failed: host setup closed before m-01.fs2 was committed",
		"says so")
	W.net_missions = { "M-01.fs2" }
	on_host_setup(W, H, 3)
	eq(W.mission_set, nil, "a later visit does not pick")
end)

test("a_carrier_that_joins_as_a_client_says_so", function(W)
	local H = hosting(W)
	W.mp_status = "MULTIPLAYER_CLIENT"              -- another player joined first and is the host
	W.state = "GS_STATE_MULTI_CLIENT_SETUP"
	frames(H, 2)
	has(H.switch_status.multi_mission, "failed: joined as a client: another player is the game's host",
		"said, as a failure the heartbeat counts"); eq(W.mission_set, nil, "nothing picked")
end)

test("host_setup_is_left_alone_by_a_session_that_carries_no_mission", function(W)
	W.state = "GS_STATE_MAIN_MENU"; W.mp_status = "MULTIPLAYER_HOST"
	W.net_missions = { "M-01.fs2" }
	local H = boot(W, { multi_role = "client" })
	eq(H.switch_status.multi_mission, nil, "no switch")
	on_host_setup(W, H, 40)
	W.state = "GS_STATE_MULTI_CLIENT_SETUP"; frames(H, 2)
	eq(W.mission_set, nil, "nothing picked"); eq(W.close_calls, nil, "nothing committed")
	eq(H.switch_status.multi_mission, nil, "and nothing said")
end)

test("a_mission_list_longer_than_the_read_bound_says_so", function(W)
	local H = hosting(W)
	H.NET_MISSIONS_MAX = 2
	on_host_setup(W, H, 1)
	eq(H.switch_status.multi_mission, "failed: the mission list is longer than the 2 entries read "
		.. "(NET_MISSIONS_MAX)", "says so")
end)

test("host_setup_on_a_build_without_the_host_setup_library_says_so", function(W)
	local H = hosting(W)
	rawset(ui, "MultiHostSetup", nil)
	on_host_setup(W, H, 1)
	eq(W.fatal, nil, "no fatal read")
	has(H.switch_status.multi_mission, "failed: this engine has no ui.MultiHostSetup", "says so")
end)

test("host_setup_on_a_build_without_the_commit_says_which_name_is_missing", function(W)
	local H = hosting(W)
	rawset(ui.MultiHostSetup, "closeMultiHostSetup", nil)
	on_host_setup(W, H, 1)
	eq(W.fatal, nil, "no fatal read")
	has(H.switch_status.multi_mission, "failed: this engine has no "
		.. "ui.MultiHostSetup.closeMultiHostSetup", "names it")
	eq(W.mission_set, nil, "nothing picked when it could not be committed")
end)

test("a_session_playing_another_part_than_it_was_given_is_an_error", function(W)
	-- issue #89's bug, as the engine reports it: a client that is the game's master
	local H = boot(W, { multi_role = "client" })
	W.mp_status = "MULTIPLAYER_MASTER"
	frames(H, 1)
	has(H.last_error, "launched as the match's client but the engine says it is "
		.. "MULTIPLAYER_MASTER", "said loudly")
end)

test("a_standalone_that_is_not_the_master_is_an_error_and_a_host_client_is_not", function(W)
	local H = boot(W, { multi_role = "standalone" })
	W.mp_status = "MULTIPLAYER_HOST"
	frames(H, 1)
	has(H.last_error, "launched as the match's standalone", "standalone")
end)

test("a_host_session_that_is_not_the_master_is_an_error", function(W)
	local H = boot(W, { multi_role = "host" })
	W.mp_status = "MULTIPLAYER_CLIENT"
	frames(H, 1)
	has(H.last_error, "launched as the match's host", "host")
end)

test("a_client_that_hosts_the_standalones_game_is_not_an_error", function(W)
	local H = boot(W, { multi_role = "client", poll_events = true })
	W.mp_status = "MULTIPLAYER_HOST"
	frames(H, 1)
	eq(H.last_error, nil, "no error")
	local m = H.read_events(0, 100, { "mission" }).events[1]
	eq(m.poll_events, true, "a client compares event states as asked")
end)

test("the_host_launches_only_once_every_player_is_ready_to_enter_the_mission", function(W)
	-- issue #89: the standalone drops a press sent before it is on its own sync screen
	W.state = "GS_STATE_MAIN_MENU"
	W.mp_status = "MULTIPLAYER_HOST"
	local H = boot(W, { multi_role = "client", multi_launch = true, skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"; frames(H, 10)
	W.net_players = { "Ready To Enter Mission", "Post Briefing Data Block Ack" }
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 5)
	eq(W.countdowns, nil, "not while a player is not ready")
	eq(W.xstr_args[2], 815, "the engine's own text for the state"); eq(W.xstr_args[3], false, "strings.tbl")
	W.net_players = { "Ready To Enter Mission", "Ready To Enter Mission" }
	frames(H, 1)
	eq(W.countdowns, 1, "pressed once all are ready")
	frames(H, 5)
	eq(W.countdowns, 1, "once")
end)

local function synced(W, status, players)
	W.state = "GS_STATE_MAIN_MENU"
	W.mp_status = status
	local H = boot(W, { multi_role = "client", multi_launch = true, skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"; frames(H, 10)
	W.net_players = players
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	return H
end

test("a_host_that_is_not_the_master_does_not_press_after_the_wait_and_says_so", function(W)
	-- the standalone would drop the press and the latch would make that final (issue #89)
	local H = synced(W, "MULTIPLAYER_HOST", { "Waiting" })
	H.LAUNCH_READY_SEC = 0.1
	frames(H, 10)
	eq(W.countdowns, nil, "not pressed")
	has(H.last_error, "multi launch: not pressed: a player was still not ready after 0.1 s "
		.. "(a player is Waiting)", "said loudly")
	local n = H.errors
	frames(H, 50)
	eq(H.errors, n, "once")
	W.net_players = { "Ready To Enter Mission" }
	frames(H, 1)
	eq(W.countdowns, 1, "a player who is late is still launched")
end)

test("the_games_master_does_not_launch_over_a_player_who_is_not_ready", function(W)
	-- its countdown would pull the other from the briefing with no loadouts exchanged
	local H = synced(W, "MULTIPLAYER_MASTER", { "Waiting", "Briefing" })
	H.LAUNCH_READY_SEC = 0.1
	frames(H, 50)
	eq(W.countdowns, nil, "not pressed"); has(H.last_error, "multi launch: not pressed", "said")
	W.net_players = { "Ready To Enter Mission", "Ready To Enter Mission" }
	frames(H, 1)
	eq(W.countdowns, 1, "pressed once both are")
end)

test("the_games_master_alone_presses_after_the_wait_and_says_so", function(W)
	local H = synced(W, "MULTIPLAYER_MASTER", { "Waiting" })
	H.LAUNCH_READY_SEC = 0.1
	frames(H, 10)
	eq(W.countdowns, 1, "pressed: the master's countdown is its own")
	has(H.last_error, "multi launch: pressed without every player ready (a player is Waiting", "said")
end)

test("the_launch_press_never_happens_on_a_dialog_frame_and_leaving_the_screen_is_said", function(W)
	local H = synced(W, "MULTIPLAYER_HOST", { "Waiting" })
	frames(H, 1)                                    -- the press waits for the player
	W.net_players = { "Ready To Enter Mission" }
	frames(H, 3, true)
	eq(W.countdowns, nil, "nothing under a popup, ready or not")
	W.net_players = { "Waiting" }
	W.state = "GS_STATE_MAIN_MENU"; frames(H, 1)
	eq(W.countdowns, nil, "not pressed off the sync screen")
	has(table.concat(H.events, "\n"), "multi launch: left the sync screen before every player was "
		.. "ready", "said")
end)

test("players_ready_reads_every_slot_and_needs_someone_listed", function(W)
	local H = boot(W, {})
	W.net_players = { "Ready To Enter Mission", nil, "Ready To Enter Mission" }    -- a gap
	local ok = H.players_ready(); eq(ok, true, "a gap in the slots is skipped, not the end")
	W.net_players = { "Ready To Enter Mission", nil, "Waiting" }
	ok = H.players_ready(); eq(ok, false, "a player after the gap still counts")
	W.net_players = {}
	local ok2, why = H.players_ready(); eq(ok2, false, "nobody listed"); eq(why, "no player listed", "why")
	rawset(ui, "MultiGeneral", nil)
	local ok3, why3 = H.players_ready()
	eq(ok3, true, "a build without the list presses at once, as before"); eq(why3, "no player list", "why")
end)

test("the_host_launches_from_the_sync_screen_only_after_the_briefing", function(W)
	W.state = "GS_STATE_MAIN_MENU"
	local H = boot(W, { multi_role = "client", multi_launch = true, skip_briefing = true })
	W.state = "GS_STATE_MULTI_MISSION_SYNC"     -- the mission-load sync, before the briefing
	frames(H, 1)
	eq(W.countdowns, nil, "no launch before the briefing")
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"     -- the post-briefing sync
	frames(H, 1)
	eq(W.countdowns, 1, "launched once")
	frames(H, 5)
	eq(W.countdowns, 1, "not repeated while the state lasts")
end)

test("single_player_never_touches_the_sync_launch", function(W)
	W.state = "GS_STATE_MAIN_MENU"
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	eq(W.countdowns, nil, "no launch")
end)

test("sync_launch_fires_only_in_the_session_that_carries_the_mission", function(W)
	-- QA SL-3 / XFA-2: a client that is not the intended host must never press Launch.
	W.state = "GS_STATE_MAIN_MENU"
	local H = boot(W, { multi_role = "client", skip_briefing = true })   -- no multi_launch
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	eq(W.countdowns, nil, "no launch without the switch")
end)

test("sync_launch_latch_resets_for_the_next_mission", function(W)
	-- QA SL-2 / CR-4 / TA-9: the second mission's pre-briefing sync must not launch.
	W.state = "GS_STATE_MAIN_MENU"
	local H = boot(W, { multi_role = "client", multi_launch = true, skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	eq(W.countdowns, 1, "first launch")
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 5)
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 1)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"      -- mission 2, before its briefing
	frames(H, 1)
	eq(W.countdowns, 1, "no launch before the second briefing")
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	eq(W.countdowns, 2, "second launch after the second briefing")
	-- an abandoned briefing (back to host setup) also clears it
	W.state = "GS_STATE_BRIEFING"
	frames(H, 10)
	W.state = "GS_STATE_MULTI_HOST_SETUP"
	frames(H, 1)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	eq(W.countdowns, 2, "no launch after an abandoned briefing")
end)

test("the_join_event_is_posted_once_so_a_cancel_is_final", function(W)
	-- QA CR-5 / XFK-4: re-entering the main hall must not re-post the join.
	W.state = "GS_STATE_INITIAL_PLAYER_SELECT"
	local H = boot(W, { multi_role = "client" })
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 1)
	local n = #W.posted
	W.state = "GS_STATE_MULTI_JOIN_GAME"
	frames(H, 1)
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 1)
	eq(#W.posted, n, "not re-posted")
end)

test("dismiss_popups_leaves_any_joining_popup_alone", function(W)
	-- QA XFK-4: prefix match, so casing or punctuation drift in the engine text cannot turn
	-- the guard into a join-cancel loop.
	local H = boot(W, { dismiss_popups = true })
	W.state = "GS_STATE_MULTI_JOIN_GAME"
	W.popup_text = "Joining netgame..."
	frames(H, 2, true)
	eq(#W.submits, 0, "left alone")
end)

test("state_name_works_on_builds_whose_gamestate_has_no_isValid", function(W)
	-- 26.0.1 and older: gamestate gained a Lua isValid() only in #7761, and an unknown index is an
	-- engine error that pcall does not catch (seen killing a 26.0.1 session at startup).
	local H = boot(W)
	local function gamestate(name)
		return setmetatable({ Name = name }, { __index = function(_, k)
			W.fatal = W.fatal or ("read missing field " .. tostring(k) .. " on gamestate")
			error("Could not find index '" .. tostring(k) .. "' in type 'gamestate'")
		end })
	end
	ba.getCurrentGameState = function() return gamestate("GS_STATE_MAIN_MENU") end
	eq(H.state_name(), "GS_STATE_MAIN_MENU", "valid handle")
	ba.getCurrentGameState = function() return gamestate("") end
	eq(H.state_name(), "none", "invalid handle")
end)


-- ---- repeatability and observability (2026-12-05) ---------------------------------------------

-- Leave a command that asks to be held until `hold` ({frame = N} or {t = T}).
local function send_held(W, seq, cmd, hold, args)
	cache(W)[string.format("cmd-%06d.json", seq)] =
		json.encode({ seq = seq, cmd = cmd, args = args or json.null, hold = hold })
end

-- Run hook `name` once with hook variables `hv`, as the engine would (the bridge subscribed to
-- it through the engine.addHook stub).
local function fire(W, name, hv)
	local fn = W.hooks_added[name]
	truthy(fn, "hook " .. name .. " installed")
	stubs.world.hv = hv
	fn()
	stubs.world.hv = nil
end

-- Issue #105 item 8: an error caught by a guard of the code that writes the event log leaves a record,
-- as the one that code was writing is lost.
local function faults(H)
	local out = {}
	for i = H.evlog.first, H.evlog.next - 1 do
		local r = H.evlog.buf[i]
		if r.k == "mission" then out[#out + 1] = "mission" end
		if r.k == "bridge_fault" then out[#out + 1] = r.where end
	end
	return table.concat(out, ",")
end

-- Hook variables whose first read is a plain Lua error, the kind a pcall catches in the engine too.
local function broken()
	return setmetatable({}, { __index = function() local none return none.x end })
end

test("a_hook_that_fails_leaves_a_fault_record_once_a_run", function(W)
	local H = boot(W, { hooks = { "On Ship Death Started", "On Ship Arrive" } })
	frames(H, 1)
	for _ = 1, 3 do fire(W, "On Ship Death Started", broken()) end
	eq(faults(H), "mission,On Ship Death Started", "once, by the hook's name")
	eq(H.errors, 3, "each is counted")
	local r = H.evlog.buf[H.evlog.next - 1]
	has(r.error, "attempt to index", "with the error"); eq(r.t, W.mission_time, "and its time")
	fire(W, "On Ship Arrive", { Ship = stubs.ship("Beta 1") })
	eq(H.evlog.buf[H.evlog.next - 1].k, "arrive", "the other hooks go on")
	W.mission_time = 1                                       -- the mission restarted
	frames(H, 1)
	fire(W, "On Ship Death Started", broken())
	eq(faults(H), "mission,On Ship Death Started,mission,On Ship Death Started", "said again in a new run")
end)

test("a_failing_look_and_frame_leave_fault_records", function(W)
	W.state, W.in_mission = "GS_STATE_MAIN_MENU", false
	local H = boot(W)
	H.record_fault("look", "in the menus")
	W.state, W.in_mission = "GS_STATE_GAME_PLAY", true
	frames(H, 1)
	eq(faults(H), "look,mission", "one before the run")
	W.goals = nil                                            -- #mn.Goals is then an error
	W.mission_time = W.mission_time + 1
	frames(H, 2)
	W.mission_time = W.mission_time + 1
	frames(H, 2)
	eq(faults(H), "look,mission,look", "the menus' fault does not silence the run's; once")
	H.observe_frame = function() local none return none.x end
	frames(H, 2)
	eq(faults(H), "look,mission,look,frame", "the frame's own work")
end)

test("a_failing_frame_body_timer_and_collision_leave_fault_records", function(W)
	local H = boot(W)
	frames(H, 1)
	H.timers[1] = { tick = function() local none return none.x end,
	                on_error = function() H.raise("a refusal", "is no fault") end }
	frames(H, 1)
	eq(faults(H), "mission,timer", "a timer writes the briefing's campaign record")
	W.player = flyer("Alpha 1", 1)
	rawset(W.player.Physics, "Velocity", "not a vector")
	collide(H, { Ship = W.player, ShipB = flyer("Iota", 2), Hitpos = vec(0, 0, 5) })
	eq(faults(H), "mission,timer,collision", "the collision hook")
	local real = H.player_ship
	H.player_ship = function()
		stubs.real_error(setmetatable({}, { __tostring = function() local none return none.x end }))
	end
	collide(H, { Ship = W.player, ShipB = flyer("Iota", 2), Hitpos = vec(0, 0, 5) })
	H.player_ship = real
	eq(H.collision_last_error, "an error that cannot be shown", "one whose own text fails"); eq(H.collision_errors, 2, "counted")
	cf.listFiles = function() local t = nil return t.x end
	frames(H, 1)
	eq(faults(H), "mission,timer,collision,frame", "the frame body")
	H.record_fault("other", "\1refused\1hint")
	eq(faults(H), "mission,timer,collision,frame", "a refusal is no fault")
end)

-- QA SL-2, CR-1, XA-1, XK-1, XN-2: the fault and the record stood before the new run's start.
test("a_run_that_was_not_noticed_at_first_says_so_after_its_start", function(W)
	for _, first in ipairs({ "hook", "collision", "frame" }) do
		local H = boot(W, { hooks = { "On Ship Death Started" } })
		frames(H, 1)
		W.mission_time = 1                                   -- the mission restarted
		local real = ba.getCurrentMPStatus
		ba.getCurrentMPStatus = function() ba.getCurrentMPStatus = real local none return none.x end
		if first == "hook" then fire(W, "On Ship Death Started", { Ship = stubs.ship("Beta 1") })
		elseif first == "collision" then collide(H, { Ship = stubs.ship("A"), ShipB = stubs.ship("B") })
		else frames(H, 1) end
		frames(H, 1)
		eq(faults(H), "mission,run,mission,run", first)
		W.mission_time = 0.5
		frames(H, 1)
		eq(faults(H), "mission,run,mission,run,mission", "and the next run is clean: " .. first)
		W.mission_time = 10
	end
end)

-- QA SL-1, TA-1, XA-2: one event's failed read was passed over, and the look called itself whole.
test("an_event_whose_read_fails_leaves_a_fault_record", function(W)
	local H = boot(W, { poll_events = true })
	W.events = { stubs.handle({ Name = "Good" }), stubs.handle({ Name = "odd (name)" }) }
	frames(H, 1)
	eq(faults(H), "mission", "a name that cannot be read is no fault"); eq(H.errors, 0, "nor an error")
	mn.evaluateSEXP = function() local none return none.x end
	W.mission_time = W.mission_time + 1
	frames(H, 1)
	eq(faults(H), "mission,look", "a later pass")
	W.mission_time = 1
	frames(H, 1)
	eq(faults(H), "mission,look,mission,look", "a run's first pass")
end)

test("a_fault_is_in_the_replies_that_an_absence_would_mislead", function(W)
	local H = boot(W, { hooks = { "On Ship Death Started", "On Mission About To End" } })
	frames(H, 1)
	eq(call(W, H, 1, "events").result.cover.faults, nil, "none yet")
	eq(call(W, H, 2, "damage").result.bridge_faults, nil, "none yet")
	eq(call(W, H, 3, "summary").result.termination_note, nil, "none yet")
	W.player = flyer("Alpha 1", 1)
	fire(W, "On Ship Death Started", broken())
	local at = "On Ship Death Started"
	has(call(W, H, 4, "events").result.cover.faults[at], "attempt to index", "events")
	has(call(W, H, 5, "sitrep").result.cover.faults[at], "attempt to index", "sitrep")
	has(call(W, H, 6, "damage").result.bridge_faults[at], "attempt to index", "damage")
	has(call(W, H, 7, "summary").result.termination_note, "a death or an end may not show here", "summary")
end)

-- QA WP-1, FR-1: a read can start in one run and end in the next, and a place says its fault once a run.
test("the_log_readers_say_every_fault_of_the_session", function(W)
	W.state, W.in_mission = "GS_STATE_MAIN_MENU", false
	local H = boot(W, { hooks = { "On Ship Death Started", "On Mission About To End" } })
	frames(H, 1)
	H.record_fault("timer", "in the briefing")
	W.player = nil
	eq(call(W, H, 1, "summary").result.termination_note, nil, "no run yet to say it of")
	eq(call(W, H, 2, "damage").result.bridge_faults, nil, "nor to count hits of")
	W.state, W.in_mission = "GS_STATE_GAME_PLAY", true
	frames(H, 1)
	fire(W, "On Ship Death Started", broken())
	local cursor = call(W, H, 3, "events").result.next
	W.mission_time = 1                                       -- the mission restarted
	frames(H, 1)
	eq(next(H.faults), nil, "none in this run")
	W.player = flyer("Alpha 1", 1)
	for n, verb in ipairs({ "events", "sitrep" }) do
		local f = call(W, H, 3 + n, verb, { since = cursor, kinds = { "death" } }).result.cover.faults
		eq(f.timer, "in the briefing", verb); has(f["On Ship Death Started"], "attempt to index", verb)
	end
	eq(call(W, H, 6, "damage").result.bridge_faults, nil, "this run's totals miss nothing")
	eq(call(W, H, 7, "summary").result.termination_note, nil, "nor does its end")
end)

test("a_first_run_that_is_never_noticed_is_said_by_damage_and_summary", function(W)
	local H = boot(W, { hooks = { "On Ship Death Started", "On Mission About To End", "On Ship Damage" } })
	ba.getCurrentMPStatus = function() local none return none.x end
	frames(H, 2)
	eq(H.run_mark.mission, nil, "no run")
	has(call(W, H, 1, "damage").result.bridge_faults.run, "attempt to index", "damage")
	has(call(W, H, 2, "summary").result.termination_note, "the bridge met an error", "summary")
end)

test("a_failing_trace_is_counted_and_no_fault_of_the_log", function(W)
	local H = boot(W)
	frames(H, 1)
	H.checkpoint = function() local none return none.x end
	W.mission_time = W.mission_time + 1
	frames(H, 1)
	eq(H.errors, 1, "counted"); eq(next(H.faults), nil, "a checkpoint is lost, no event record")
end)

test("a_fault_whose_error_is_long_or_cannot_be_shown", function(W)
	local H = boot(W)
	H.record_fault("a", string.rep("x", 199) .. "\195\169" .. "tail")
	eq(H.faults.a, string.rep("x", 199), "cut before the character it would have split")
	H.record_fault("b", string.rep("x", 198) .. "\195\169" .. "tail")
	eq(H.faults.b, string.rep("x", 198) .. "\195\169", "a whole one stays")
	H.record_fault("c", setmetatable({}, { __tostring = function() local none return none.x end }))
	eq(H.faults.c, "an error that cannot be shown", "its own text fails"); eq(H.errors, 3, "counted")
end)

test("a_standalones_fault_is_on_disk_at_once", function(W)
	-- it has no paced write, and its end hook may be what failed (QA SL-9, XN-7)
	local H = boot(W, { hooks = { "On Ship Death Started", "On Mission About To End" }, multi_role = "standalone" })
	fire(W, "On Ship Death Started", broken())
	has(cache(W)["events-0000.txt"], "bridge_fault", "written")
end)

-- A weapon (or beam) object fired by `parent`, typed by breed as the engine hands it over.
local function shot(parent, breed, class, extra)
	local t = { getBreedName = function() return breed or "Weapon" end,
	            Class = { Name = class or "Subach HL-7" }, Parent = parent or stubs.ghost() }
	if breed == "Beam" then t.ParentShip = parent end
	for k, v in pairs(extra or {}) do t[k] = v end
	return stubs.handle(t)
end

local ALL_HOOKS = { "On Ship Damage", "On Ship Death Started", "On Ship Arrive", "On Ship Depart",
                    "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
                    "On Mission About To End", "On Load Complete", "On State End",
                    "On Mission Goal Status Changed" }

test("a_standalone_logs_a_goal_when_the_engine_decides_it", function(W)
	-- issue #89: no frame runs there, so the once-a-second look at goals never does; the hook
	-- does, with no frame before it, and its record follows the run's own mission record
	local H = boot(W, { multi_role = "standalone", hooks = ALL_HOOKS })
	W.mp_status = "MULTIPLAYER_MASTER"
	eq(H.hooks_status["On Mission Goal Status Changed"], "installed", "subscribed")
	W.hv = { Name = "Destroy cargo", Type = 1, State = true }
	W.hooks_added["On Mission Goal Status Changed"]()
	W.hv = { Name = "Protect Iota", Type = 2, State = false }
	W.hooks_added["On Mission Goal Status Changed"]()
	local e = H.read_events(0, 100).events
	eq(#e, 3, "the run and two goals"); eq(e[1].k, "mission", "the run first")
	eq(e[2].k, "goal", "goal"); eq(e[2].name, "Destroy cargo", "name")
	eq(e[2].status, "complete", "completed"); eq(e[2].was, "incomplete", "from incomplete")
	eq(e[3].name, "Protect Iota", "second"); eq(e[3].status, "failed", "failed")
	has(cache(W)["events-0000.txt"], "Protect Iota", "on disk at once: no frame will write it")
	eq(H.last_error, nil, "no error")
end)

test("a_player_session_does_not_subscribe_to_the_goal_hook_it_polls_goals", function(W)
	-- a second record of every goal otherwise; and its status table does not list the hook, so
	-- nothing reads as missing there
	-- as a launch hands it over (the hook off the list), handed over all the same, and no list
	local GOAL, given = "On Mission Goal Status Changed", {}
	for _, h in ipairs(ALL_HOOKS) do if h ~= GOAL then given[#given + 1] = h end end
	for _, role in ipairs({ false, "client", "host" }) do
		for i, list in ipairs({ given, ALL_HOOKS, false }) do
			W.hooks_added = {}
			local H = boot(W, { multi_role = role or nil, hooks = list or nil })
			local what = tostring(role) .. " list " .. i
			eq(W.hooks_added[GOAL], nil, "not subscribed: " .. what)
			eq(H.hooks_status[GOAL], nil, "not listed: " .. what)
			if list then eq(H.hooks_status["On State End"], "installed", "the others: " .. what) end
		end
	end
end)

test("a_standalone_on_a_build_without_the_goal_hook_says_so_in_its_mission_record", function(W)
	local most = {}
	for _, h in ipairs(ALL_HOOKS) do
		if h ~= "On Mission Goal Status Changed" then most[#most + 1] = h end
	end
	local H = boot(W, { multi_role = "standalone", hooks = most, hooks_from = "reference" })
	W.mp_status = "MULTIPLAYER_MASTER"
	W.hv = {}; W.hooks_added["On Mission About To End"]()   -- a hook: a standalone has no frames
	local m = H.read_events(0, 100, { "mission" }).events[1]
	eq(m.hooks["On Mission Goal Status Changed"], "not in this build", "goals cannot be logged")
	eq(W.hooks_added["On Mission Goal Status Changed"], nil, "never asked for")
end)

test("reply_says_when_the_bridge_took_the_command", function(W)
	local H = boot(W)
	frames(H, 3)
	W.mission_time = 12.5
	local r = call(W, H, 1, "sync")
	eq(r.at.frame, 4, "gameplay frame")
	eq(r.at.t, 12.5, "mission time")
	eq(r.at.state, "GS_STATE_GAME_PLAY", "state")
	eq(H.claims[1], nil, "claim forgotten after the reply")
end)

test("held_commands_wait_for_their_frame_and_time_and_keep_their_order", function(W)
	local H = boot(W)
	send_held(W, 1, "sync", { frame = 5 })
	send(W, 2, "sync")                                    -- issued after 1: waits behind it
	frames(H, 4)
	eq(reply(W, 1), nil, "held until frame 5")
	eq(reply(W, 2), nil, "later command waits behind a held one")
	truthy(cache(W)["cmd-000001.json"], "a held command stays unclaimed (withdrawable)")
	frames(H, 1)
	eq(reply(W, 1).result.frame, 5, "ran on frame 5")
	eq(reply(W, 2).result.frame, 5, "then the next one")
	send_held(W, 3, "sync", { t = 20 })
	frames(H, 2)
	eq(reply(W, 3), nil, "held until mission time 20")
	W.mission_time = 20
	frames(H, 1, true)
	eq(reply(W, 3), nil, "a popup frame releases nothing")
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	eq(reply(W, 3), nil, "a paused frame releases nothing")
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 1)
	eq(reply(W, 3).result.t, 20, "released at its time")
	eq(reply(W, 3).at.epoch, 0, "the stamp names the run")
	send_held(W, 4, "sync", { t = 5, epoch = 1 })            -- a time from the next run
	frames(H, 2)
	eq(reply(W, 4), nil, "an earlier run's later time does not release it")
	W.mission_time = 6                                        -- restart: clock back, epoch 1
	frames(H, 1)
	eq(reply(W, 4).at.epoch, 1, "released in its own run")
end)

test("hooks_are_subscribed_only_when_the_build_has_them", function(W)
	local H = boot(W, { hooks = { "On Ship Damage", "On Ship Arrive" } })
	truthy(W.hooks_added["On Ship Damage"], "damage subscribed")
	truthy(W.hooks_added["On Ship Arrive"], "arrive subscribed")
	eq(W.hooks_added["On Ship Depart"], nil, "depart never asked for")
	local r = call(W, H, 1, "bridge_info")
	eq(r.result.hooks["On Ship Damage"], "installed", "status")
	-- the list came from a scan of the binary (no hooks_from: the same), which can miss a name
	eq(r.result.hooks["On Ship Depart"], "not found in this build's file (a scan, which can miss a name)",
		"a scan's miss is not a verdict")
	-- no tool is named: this text reaches sandboxed sessions, where api_docs must not be advised
	truthy(not string.find(r.result.hooks["On Ship Depart"], "api_docs", 1, true), "it names no remedy")
	-- the launcher's own word for a scanned list reads the same as none
	W.hooks_added = {}
	local Hs = boot(W, { hooks = { "On Ship Arrive" }, hooks_from = "scan" })
	eq(Hs.hooks_status["On Ship Arrive"], "installed", "scan: what is on the list is subscribed")
	has(Hs.hooks_status["On Ship Depart"], "not found in this build's file", "scan: off the list is a miss")
	-- no list at all (a file the scan could not read), whatever hooks_from says
	W.hooks_added = {}
	local Hn = boot(W, { hooks_from = "scan" })
	has(Hn.hooks_status["On Ship Depart"], "not listed by the harness", "no list is neither")
	eq(next(W.hooks_added), nil, "and nothing is subscribed")
	-- the build's own list (api_docs made its reference): a name not on it is not in the build
	W.hooks_added = {}
	local H3 = boot(W, { hooks = { "On Ship Arrive" }, hooks_from = "reference" })
	eq(H3.hooks_status["On Ship Depart"], "not in this build", "the engine's own list")
	eq(H3.hooks_status["On Ship Arrive"], "installed", "and what is on it is subscribed")
	-- No hook list (an older fsoctl, or the unit tier's plain boot): nothing is subscribed.
	W.hooks_added = {}
	cache(W)["switches.txt"] = nil
	local H2 = boot(W)
	eq(next(W.hooks_added), nil, "no list, no subscriptions")
	has(H2.hooks_status["On Ship Damage"], "not listed by the harness", "and it does not blame the build")
end)

test("a_failing_addhook_is_reported_not_raised", function(W)
	-- addHook returns false on bad arguments (engine.cpp:36-38); an unknown NAME is not catchable
	-- on a real engine (the stub records it as fatal), so it has no case here
	engine = newproxy(true)
	getmetatable(engine).__index = { addHook = function(name) return name ~= "On Ship Depart" end }
	getmetatable(engine).__ademembers = getmetatable(engine).__index   -- as ADE lists it
	local H = boot(W, { hooks = { "On Ship Depart", "On Ship Damage" } })
	has(H.hooks_status["On Ship Depart"], "returned false", "false")
	eq(H.hooks_status["On Ship Damage"], "installed", "the others still go in")
	engine = nil
	H = boot(W, { hooks = { "On Ship Arrive" } })
	eq(H.hooks_status["On Ship Arrive"], "failed: engine.addHook missing", "no engine library")
	-- issue #63: an engine library without addHook is asked through its member list, not read
	engine = newproxy(true)
	getmetatable(engine).__ademembers = {}
	getmetatable(engine).__index = function(_, k) W.fatal = "read missing name engine." .. k end
	H = boot(W, { hooks = { "On Ship Arrive" } })
	eq(H.hooks_status["On Ship Arrive"], "failed: engine.addHook missing", "no addHook")
	engine = nil
end)

test("damage_is_summed_per_second_and_kept_in_the_ledger", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local mara = flyer("Mara 1", 7)
	local laser = shot(mara)
	for _ = 1, 3 do
		fire(W, "On Ship Damage", { Target = W.player, Attacker = mara, Source = laser,
		                            SourceKind = "NON_BEAM_WEAPON", HullDamage = 5, ShieldDamage = 2,
		                            LethalHit = false })
	end
	local r = H.read_events(0, 100, { "damage" })
	eq(#r.events, 0, "a read does not log the open second")
	eq(#r.open_damage, 1, "it shows it, provisional"); eq(r.open_damage[1].hits, 3, "all 3 hits")
	truthy(r.open_damage[1].provisional, "marked provisional")
	eq(#H.read_events(0, 100, { "damage" }).events, 0, "reading again changes nothing")
	W.mission_time = 11
	fire(W, "On Ship Damage", { Target = W.player, Attacker = mara, Source = laser,
	                            SourceKind = "NON_BEAM_WEAPON", HullDamage = 1, ShieldDamage = 0,
	                            LethalHit = true })
	frames(H, 1)
	W.mission_time = 12
	frames(H, 1)
	local recs = H.read_events(0, 100, { "damage" }).events
	eq(#recs, 2, "one record per second, logged when the second ends")
	eq(recs[1].sec, 10, "stamped with the second it sums"); eq(recs[2].sec, 11, "and the next")
	eq(recs[1].hits, 3, "hits"); eq(recs[1].hull, 15, "hull"); eq(recs[1].shield, 6, "shield")
	eq(recs[1].attacker, "Mara 1", "attacker"); eq(recs[1].weapon, "Subach HL-7", "weapon")
	eq(recs[1].target, "Alpha 1", "target"); eq(recs[1].source, "NON_BEAM_WEAPON", "source kind")
	eq(recs[2].lethal, 1, "lethal hits counted")
	local lethal = H.read_events(0, 100, { "player_lethal_hit" }).events
	eq(#lethal, 1, "the player's lethal hit has its own record")
	eq(lethal[1].via, "weapon", "via")
	local d = call(W, H, 1, "damage", { target = "alpha 1" }).result
	eq(d.available, true, "hook installed")
	eq(d.total_rows, 1, "one (target, attacker, weapon) row")
	eq(d.rows[1].hull, 16, "ledger hull"); eq(d.rows[1].hits, 4, "ledger hits")
	eq(#call(W, H, 2, "damage", { target = "Iota" }).result.rows, 0, "filtered by target")
end)

test("damage_wait_meets_on_the_matching_hit_after_its_baseline", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local mara = flyer("Mara 1", 7)
	local laser = shot(mara)
	local function hit(lethal)
		fire(W, "On Ship Damage", { Target = W.player, Attacker = mara, Source = laser,
		                            SourceKind = "NON_BEAM_WEAPON", HullDamage = 4, ShieldDamage = 1,
		                            LethalHit = lethal })
	end
	hit(false)
	local base = call(W, H, 1, "check", { kind = "damage", value = { since = 0 } }).result
	eq(base.detail.total, 1, "one hit counted")
	-- a hit before the baseline never meets the wait
	local r = call(W, H, 2, "check", { kind = "damage", value = { since = 1 } }).result
	eq(r.met, false, "nothing after the baseline yet")
	hit(false)
	r = call(W, H, 3, "check", { kind = "damage", value = { since = 1, target = "alpha 1",
	                                                       attacker = "MARA 1" } }).result
	eq(r.met, true, "target and attacker match without regard to case")
	eq(r.detail.hit.n, 2, "the matching hit"); eq(r.detail.hit.hull, 4, "its hull damage")
	eq(r.detail.hit.weapon, "Subach HL-7", "its weapon")
	r = call(W, H, 4, "check", { kind = "damage", value = { since = 1, lethal = true } }).result
	eq(r.met, false, "no lethal hit yet")
	hit(true)
	r = call(W, H, 5, "check", { kind = "damage", value = { since = 1, lethal = true } }).result
	eq(r.met, true, "the lethal hit"); eq(r.detail.hit.n, 3, "found at its number")
	r = call(W, H, 6, "check", { kind = "damage", value = { since = 0, attacker = "Iota 1" } }).result
	eq(r.met, false, "another attacker never matches")
end)

test("a_seeded_launch_seeds_math_random", function(W)
	boot(W, { seed = 1234 })
	local a = { math.random(1000000), math.random(1000000), math.random(1000000) }
	math.randomseed(99)
	boot(W, { seed = 1234 })
	local b = { math.random(1000000), math.random(1000000), math.random(1000000) }
	eq(table.concat(a, ","), table.concat(b, ","), "same seed, same Lua draws")
end)

test("damage_wait_keeps_only_the_newest_hits", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	H.HIT_KEEP = 4
	for _ = 1, 10 do
		fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 1,
		                            ShieldDamage = 0 })
	end
	local kept = 0
	for _ in pairs(H.hits) do kept = kept + 1 end
	eq(kept, 4, "the record stays bounded")
	local r = call(W, H, 1, "check", { kind = "damage", value = { since = 0 } }).result
	eq(r.met, true, "a wait from before the kept window still meets"); eq(r.detail.hit.n, 7, "oldest kept")
end)

test("damage_ledger_starts_again_on_a_new_run", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	frames(H, 1)
	fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 3,
	                            ShieldDamage = 0 })
	eq(call(W, H, 1, "damage", {}).result.total_rows, 1, "one row")
	W.mission_time = 1                                      -- clock jumped back: a restart
	frames(H, 1)
	eq(call(W, H, 2, "damage", {}).result.total_rows, 0, "a restart clears the ledger")
end)

test("death_names_the_ship_behind_the_weapon_or_beam", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	frames(H, 1)                         -- the run's first frame starts its record (and outcome)
	local iota = W.ships[2]
	fire(W, "On Ship Death Started", { Ship = iota, Killer = shot(W.player) })
	local mara = flyer("Mara 1", 7)
	fire(W, "On Ship Death Started", { Ship = mara, Killer = shot(W.player, "Beam", "TerSlash") })
	fire(W, "On Ship Death Started", { Ship = shot(mara) })      -- not a ship: ignored
	local d = H.read_events(0, 100, { "death" }).events
	eq(#d, 2, "two ship deaths")
	eq(d[1].ship, "Iota", "ship"); eq(d[1].killer, "Alpha 1", "killer")
	eq(d[1].killer_kind, "weapon", "kind"); eq(d[1].weapon, "Subach HL-7", "weapon")
	eq(d[2].killer, "Alpha 1", "beam's parent ship"); eq(d[2].weapon, "TerSlash", "beam class")
	eq(H.termination, nil, "not the player")
	fire(W, "On Ship Death Started", { Ship = W.player, Killer = shot(mara) })
	eq(H.termination, "player_died", "the player's death ends the run")
	eq(call(W, H, 1, "summary").result.termination, "player_died", "summary")
end)

test("arrivals_departures_subsystems_and_messages_are_logged", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local iota = W.ships[2]
	fire(W, "On Ship Arrive", { Ship = iota })
	fire(W, "On Ship Depart", { Ship = iota, Method = "SHIP_DEPARTED_WARP" })
	fire(W, "On Subsystem Destroyed", { Ship = iota, Subsystem = stubs.handle({ Name = "engine" }) })
	fire(W, "On Message Received", { Name = "Hello", SenderString = "Command",
	                                 Message = string.rep("x", 400), Builtin = false })
	fire(W, "On HUD Message Received", { Text = "Alpha 2 destroyed" })
	local e = H.read_events(0, 100).events
	local kinds = {}
	for _, r in ipairs(e) do kinds[#kinds + 1] = r.k end
	eq(table.concat(kinds, ","), "mission,arrive,depart,subsystem,message,hud", "the run's marker first, then kinds in order")
	eq(e[3].method, "SHIP_DEPARTED_WARP", "depart method"); eq(e[4].subsystem, "engine", "subsystem")
	eq(#e[5].text, 303, "long message clipped"); eq(e[5].sender, "Command", "sender")
	fire(W, "On Mission About To End", {})                -- a hook with no variables
	eq(H.termination, "mission_end", "the mission ended without the player dying")
	eq(H.read_events(0, 100, { "mission_end" }).events[1].k, "mission_end", "logged")
end)

test("a_failing_hook_is_counted_not_raised", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local errors = H.errors
	fire(W, "On Ship Arrive", { Ship = stubs.handle({
		getBreedName = function() stubs.real_error("boom") end }) })
	eq(W.fatal, nil, "no fatal")
	eq(H.errors, errors + 1, "counted")
	has(H.last_error, "boom", "kept for bridge_info")
end)

test("events_read_from_a_cursor_with_kinds_and_a_dropped_flag", function(W)
	local H = boot(W)
	for i = 1, 6 do H.log_event(i % 2 == 0 and "b" or "a", { n = i }) end
	local r = H.read_events(0, 4)
	eq(#r.events, 4, "limit"); eq(r.next, 5, "cursor"); eq(r.events[1].n, 1, "oldest first")
	r = H.read_events(r.next, 100)
	eq(#r.events, 2, "the rest"); eq(r.next, 7, "cursor at the end")
	r = H.read_events(0, 100, { "b" })
	eq(#r.events, 3, "kind filter")
	eq(r.events[1].i, 2, "records keep their index")
	H.EVENT_CAP = 3
	H.log_event("a", { n = 7 })
	eq(H.evlog.first, 5, "oldest records dropped past the cap")
	eq(H.read_events(2, 100).dropped, true, "a cursor behind the log says so")
	eq(H.read_events(0, 100).dropped, false, "from the start is not a loss")
	eq(H.read_events(5, 100).dropped, false, "a current cursor loses nothing")
	local c = call(W, H, 1, "events", { since = 5, kinds = { "a" } }).result
	eq(c.events[1].n, 7, "the events command reads the same log")
	H.HEARTBEAT_EVERY = 1                    -- the heartbeat goes out at the start of each frame
	frames(H, 1)
	eq(heartbeat(W).events_next, H.evlog.next, "the heartbeat carries the log's end")
end)

test("an_early_restart_is_a_new_run_and_counts_once", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 1.0
	frames(H, 1)
	eq(H.run_epoch, 0, "first run")
	H.termination = "player_died"
	fire(W, "On Mission About To End", {})          -- restart while the clock reads 1.0 s
	fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 1,
	                            ShieldDamage = 0 })  -- a hook between the end and the new run
	eq(H.run_epoch, 0, "a hook in between does not start the new run")
	W.mission_time = 1.8                            -- the new run's first frame reads later
	frames(H, 1)
	eq(H.run_epoch, 1, "the first gameplay frame after the end is the new run")
	eq(H.termination, nil, "the old run's ending is not the new run's (TA-5)")
	W.mission_time = 1.9
	frames(H, 2)
	eq(H.run_epoch, 1, "and it is counted once")
	eq(#H.read_events(0, 100, { "mission" }).events, 2, "a mission record for each run")
end)

test("state_changes_and_new_runs_are_logged", function(W)
	local H = boot(W, { seed = 42 })
	frames(H, 1)
	local m = H.read_events(0, 100, { "mission" }).events
	eq(#m, 1, "a mission record on the first gameplay frame")
	eq(m[1].seed, 42, "carries the seed"); eq(m[1].epoch, 0, "epoch")
	eq(#H.read_events(0, 100, { "state" }).events, 1, "the first state seen")
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	local s = H.read_events(0, 100, { "state" }).events
	eq(s[2].from, "GS_STATE_GAME_PLAY", "from"); eq(s[2].to, "GS_STATE_GAME_PAUSED", "to")
	W.state = "GS_STATE_GAME_PLAY"
	W.mission_time = 2
	frames(H, 1)
	eq(#H.read_events(0, 100, { "mission" }).events, 2, "a restart is a new run")
end)

test("goal_changes_are_logged_once_per_change", function(W)
	local H = boot(W)
	frames(H, 1)
	W.goals[1].isGoalSatisfied = 1
	frames(H, 1)
	eq(#H.read_events(0, 100, { "goal" }).events, 0, "compared once per mission second")
	W.mission_time = 11
	frames(H, 3)
	local g = H.read_events(0, 100, { "goal" }).events
	eq(#g, 1, "one change"); eq(g[1].status, "complete", "status"); eq(g[1].was, "incomplete", "was")
	eq(#W.sexps, 0, "event states are not polled without the switch")
	eq(g[1].first_look, nil, "a change seen after a first look is not marked as one")
	eq(g[1].final_look, nil, "nor, seen by a pass on a gameplay frame, as a final look")
end)

test("a_goal_already_decided_at_a_runs_first_look_is_logged_on_that_look", function(W)
	-- every goal is incomplete when a mission is loaded, so one that reads complete or failed at
	-- the first look changed before it (it used to be the baseline, and was never in the log)
	W.goals = { stubs.handle({ Name = "Done", isGoalSatisfied = 1 }),
	            stubs.handle({ Name = "Lost", isGoalSatisfied = 0 }),
	            stubs.handle({ Name = "Open", isGoalSatisfied = 2 }),
	            stubs.handle({ Name = "Odd", isGoalSatisfied = 7 }) }   -- reads "unknown"
	local H = boot(W)
	frames(H, 1)
	local g = H.read_events(0, 100, { "goal" }).events
	eq(#g, 2, "the two decided goals: not the open one, not the one with an unrecognised status")
	eq(g[1].name .. ":" .. g[1].status .. ":" .. g[1].was, "Done:complete:incomplete", "complete")
	eq(g[2].name .. ":" .. g[2].status .. ":" .. g[2].was, "Lost:failed:incomplete", "failed")
	eq(g[1].first_look, true, "marked as a first look"); eq(g[2].first_look, true, "both")
	W.mission_time = 11; frames(H, 1)
	eq(#H.read_events(0, 100, { "goal" }).events, 2, "once, not on every pass")
	W.goals[3].isGoalSatisfied = 1
	W.goals[4].isGoalSatisfied = 0
	W.mission_time = 12; frames(H, 1)
	g = H.read_events(0, 100, { "goal" }).events
	eq(#g, 4, "later changes as before")
	eq(g[3].name .. ":" .. g[3].was, "Open:incomplete", "from the status last seen")
	eq(g[4].name .. ":" .. g[4].was, "Odd:unknown", "also when that was unknown")
	eq(g[3].first_look, nil, "and without the mark")
	eq(g[4].first_look, nil, "also after a look that read unknown")
	-- The clock going back starts a new run for the bridge. The stand-in keeps its answers (a
	-- real restart would reset them), so this pins that a new run forgets the statuses it kept.
	W.mission_time = 1; frames(H, 1)
	eq(#H.read_events(0, 100, { "goal" }).events, 8, "and logs the four it finds decided")
end)

test("event_changes_are_polled_only_when_asked", function(W)
	local H = boot(W, { poll_events = true })
	frames(H, 1)
	truthy(#W.sexps > 0, "event states read")
	W.sexp_fn = function(text) return string.find(text, "is-event-true", 1, true) ~= nil
		and string.find(text, "Arrival", 1, true) ~= nil end
	W.mission_time = 11
	frames(H, 1)
	local e = H.read_events(0, 100, { "event" }).events
	eq(#e, 1, "one event changed"); eq(e[1].name, "Arrival", "name"); eq(e[1].status, "true", "status")
end)

-- How many events a slice of the stand-in's sexp log asked about, and the most times any one
-- of them was asked whether it is true (once per look).
local function events_asked(W, from)
	local asked, n, most = {}, 0, 0
	for k = from + 1, #W.sexps do
		local name = string.match(W.sexps[k], "!(E%d+)!")     -- a name is quoted with ! in a sexp
		if name and string.find(W.sexps[k], "is-event-true", 1, true) then
			if not asked[name] then asked[name] = 0; n = n + 1 end
			asked[name] = asked[name] + 1
			most = math.max(most, asked[name])
		end
	end
	return n, most
end

-- A mission of `count` events E1..En; `on` holds the names that read true.
local function long_mission(W, count, on)
	W.events = {}
	for n = 1, count do W.events[n] = stubs.handle({ Name = "E" .. n }) end
	W.sexp_fn = function(text)
		local name = string.match(text, "!(E%d+)!")
		return string.find(text, "is-event-true", 1, true) ~= nil and on[name] == true
	end
end

test("every_event_of_a_long_mission_is_watched_a_bounded_number_a_second", function(W)
	-- 250 events: the 230th must not be invisible (it was, when only the first 100 were compared)
	local on = {}
	long_mission(W, 250, on)
	local H = boot(W, { poll_events = true })
	W.mission_time = 11
	frames(H, 1)
	eq(events_asked(W, 0), 250, "a run's first pass looks at every event")
	eq(#H.read_events(0, 100, { "event" }).events, 0, "a first look at pending events logs nothing")
	-- changed right after the first pass: late, never lost (it was lost while the first looks
	-- at events past 100 were spread over the next passes)
	for _, name in ipairs({ "E1", "E100", "E101", "E230", "E250" }) do on[name] = true end
	for _, sec in ipairs({ 12, 15, 20 }) do      -- a pass per frame, however many seconds went by
		W.mission_time = sec
		local before = #W.sexps
		frames(H, 1)
		truthy(#W.sexps - before <= 2 * H.EVENT_POLL_MAX, "at most EVENT_POLL_MAX events a pass")
		local asked, most = events_asked(W, before)
		eq(asked, H.EVENT_POLL_MAX, "EVENT_POLL_MAX different events"); eq(most, 1, "each once")
	end
	local e = H.read_events(0, 100, { "event" }).events
	local got = {}
	for _, r in ipairs(e) do got[#got + 1] = r.name .. ":" .. r.status .. ":" .. r.was end
	table.sort(got)
	eq(table.concat(got, " "), "E100:true:pending E101:true:pending E1:true:pending "
		.. "E230:true:pending E250:true:pending", "each change once, three passes at most")
end)

test("an_event_already_decided_at_a_runs_first_look_is_logged_on_that_look", function(W)
	-- every event is pending when a run starts, so one that reads true or false at the first
	-- look changed before it (it used to be the baseline, and was never in the log)
	-- "START" is a second event the engine answers for as "Start" (its lookup ignores case)
	W.events = { stubs.handle({ Name = "Start" }), stubs.handle({ Name = "Never" }),
	             stubs.handle({ Name = "Later" }), stubs.handle({ Name = "START" }) }
	local later = false
	W.sexp_fn = function(text)
		local is_true = string.find(text, "is-event-true", 1, true) ~= nil
		if string.find(string.lower(text), "!start!", 1, true) then return is_true end
		if string.find(text, "!Never!", 1, true) then return not is_true end
		return later and is_true
	end
	local H = boot(W, { poll_events = true })
	W.mission_time = 1; frames(H, 1)
	local e = H.read_events(0, 100, { "event" }).events
	eq(#e, 2, "the two decided events once each: not the pending one, not the second spelling")
	eq(e[1].name .. ":" .. e[1].status .. ":" .. e[1].was, "Start:true:pending", "true at the start")
	eq(e[2].name .. ":" .. e[2].status .. ":" .. e[2].was, "Never:false:pending", "false at the start")
	W.mission_time = 2; frames(H, 1)
	eq(#H.read_events(0, 100, { "event" }).events, 2, "once, not on every pass")
	later = true
	W.mission_time = 3; frames(H, 1)
	e = H.read_events(0, 100, { "event" }).events
	eq(#e, 3, "a later change as before"); eq(e[3].was, "pending", "from pending")
	eq(e[1].first_look, true, "a first-look record says it is one"); eq(e[2].first_look, true, "both")
	eq(e[3].first_look, nil, "a change seen after a look at pending does not")
	-- The clock going back starts a new run for the bridge. The stand-in keeps its answers, so
	-- this pins that a new run forgets the statuses it kept and logs what it finds decided.
	W.mission_time = 1; frames(H, 1)
	eq(#H.read_events(0, 100, { "event" }).events, 6, "a new run logs what it finds decided")
end)

test("an_advance_waiting_on_any_event_stops_when_a_new_run_finds_one_decided", function(W)
	-- the cost of logging first looks: an advance that is running when a run starts (a restart
	-- during it) stops on an event that run finds already decided
	W.events = { stubs.handle({ Name = "Start" }) }
	W.sexp_fn = function(text) return string.find(text, "is-event-true", 1, true) ~= nil end
	local H = boot(W, { poll_events = true })
	W.mission_time = 5; frames(H, 1)                 -- the first run's first look logs it
	send(W, 1, "advance", { seconds = 60, interrupts = { "event" }, pause_after = false })
	frames(H, 1)
	W.mission_time = 6; frames(H, 1)
	eq(reply(W, 1), nil, "an advance taken after that first look is not stopped by it")
	W.mission_time = 1; frames(H, 2)                 -- the mission restarts under the advance
	local r = reply(W, 1).result
	eq(r.stopped_because, "interrupt", "the new run's first look stops it")
	eq(r.interrupt.k, "event", "on the event record"); eq(r.interrupt.name, "Start", "which")
	eq(r.interrupt.was, "pending", "logged as a change from pending")
	eq(r.interrupt.first_look, true, "and marked as a first look")
end)

test("a_restart_or_another_mission_looks_at_every_event_again", function(W)
	local on = {}
	long_mission(W, 250, on)
	local H = boot(W, { poll_events = true })
	W.mission_time = 11; frames(H, 1)
	W.mission_time = 12; frames(H, 1)               -- part of the way round
	W.mission_time = 1                               -- clock jumped back: the mission restarted
	local before = #W.sexps
	frames(H, 1)
	eq(H.run_epoch, 1, "a new run")
	eq(events_asked(W, before), 250, "whose first pass is every event again")
	on.E230 = true
	for sec = 2, 4 do W.mission_time = sec; frames(H, 1) end
	eq(#H.read_events(0, 100, { "event" }).events, 1, "so a change early in the new run is logged")
	-- another mission with fewer events than the place the last pass stopped at
	on.E230 = nil
	long_mission(W, 3, on)
	W.mission_file = "sm1-02"; W.mission_time = 1
	before = #W.sexps
	frames(H, 1)
	eq(events_asked(W, before), 3, "the shorter list is read from its start")
	on.E2 = true
	W.mission_time = 2; frames(H, 1)
	local e = H.read_events(0, 100, { "event" }).events
	eq(e[#e].name, "E2", "and compared every pass")
	eq(H.errors, 0, "with no error on the way")
end)

test("event_watching_at_the_edges_of_the_per_pass_bound", function(W)
	for _, count in ipairs({ 0, 100, 101 }) do
		local on = {}
		long_mission(W, count, on)
		local H = boot(W, { poll_events = true })
		W.mission_time = 11; frames(H, 1)
		if count > 0 then on["E" .. count] = true end
		W.mission_time = 12; frames(H, 1)
		W.mission_time = 13; frames(H, 1)
		eq(#H.read_events(0, 100, { "event" }).events, count > 0 and 1 or 0,
			count .. " events: the last one's change is logged once within two passes")
		eq(H.errors, 0, count .. " events: no error")
	end
end)

test("events_sharing_a_name_log_one_change_not_one_each", function(W)
	-- status is asked by name and the engine answers for the first of them
	W.events = { stubs.handle({ Name = "Dup" }), stubs.handle({ Name = "Dup" }) }
	local flipped = false
	W.sexp_fn = function(text)
		return flipped and string.find(text, "is-event-true", 1, true) ~= nil
	end
	local H = boot(W, { poll_events = true })
	W.mission_time = 11; frames(H, 1)
	flipped = true
	W.mission_time = 12; frames(H, 1)
	W.mission_time = 13; frames(H, 1)
	eq(#H.read_events(0, 100, { "event" }).events, 1, "one record, and no flapping after it")
end)

test("events_whose_names_differ_only_in_case_log_one_change", function(W)
	-- the engine's lookup ignores case, so both names read the first event's status
	W.events = { stubs.handle({ Name = "Wave" }), stubs.handle({ Name = "wave" }) }
	local flipped = false
	W.sexp_fn = function(text)
		return flipped and string.find(text, "is-event-true", 1, true) ~= nil
	end
	local H = boot(W, { poll_events = true })
	W.mission_time = 11; frames(H, 1)
	flipped = true
	W.mission_time = 12; frames(H, 1)
	eq(#H.read_events(0, 100, { "event" }).events, 1, "one record for the one change")
end)

test("an_event_that_cannot_be_read_is_reported_once_a_run", function(W)
	-- A parenthesis or a quote cannot go into a sexp at all ("Retrieval", which holds the letters
	-- e-v-a-l, used to be refused too: issue #32 item 6)
	W.events = { stubs.handle({ Name = "Bad (One)" }), stubs.handle({ Name = "Fine" }),
	             stubs.handle({ Name = "Lights Off (Small)" }) }
	local on = false
	W.sexp_fn = function(text)
		return on and string.find(text, "is-event-true", 1, true) ~= nil
	end
	local H = boot(W, { poll_events = true })
	W.mission_time = 11; frames(H, 1)
	local n = H.read_events(0, 100, { "events_unwatched" }).events
	eq(#n, 1, "the first pass says so, in the event log")
	eq(n[1].count, 2, "how many"); eq(n[1].name, "Bad (One)", "the first of them")
	truthy(n[1].reason, "and why")
	eq(H.errors, 0, "an oddly named event is not a bridge error")
	on = true
	W.mission_time = 12; frames(H, 1)
	W.mission_time = 13; frames(H, 1)
	eq(#H.read_events(0, 100, { "events_unwatched" }).events, 1, "later passes do not repeat it")
	local e = H.read_events(0, 100, { "event" }).events
	eq(#e, 1, "the readable event is still watched"); eq(e[1].name, "Fine", "which")
	W.mission_time = 1; frames(H, 1)                 -- a restart is a new run
	eq(#H.read_events(0, 100, { "events_unwatched" }).events, 2, "a new run says it again")
end)

-- A mission's end as the engine runs it: the About To End hook with the mission still on, the
-- mission stopped, then On State End for the state that was left.
local function end_the_mission(W)
	fire(W, "On Mission About To End", {})
	W.in_mission = false
	fire(W, "On State End", {})
end

local function changes(H)
	local got = {}
	for _, r in ipairs(H.read_events(0, 1000, { "event", "goal", "mission_end" }).events) do
		got[#got + 1] = r.k == "mission_end" and "END"
			or (r.name .. ":" .. r.was .. ">" .. r.status .. (r.first_look and ":first" or "")
			    .. (r.final_look and ":final" or ""))
	end
	return table.concat(got, " ")
end

test("a_change_after_a_runs_last_pass_is_logged_by_a_final_look", function(W)
	-- 250 events, so a later pass compares only 100 of them. After the run's last pass: E3 (in
	-- the next pass's reach), E240 (out of it), and the goal.
	local on = {}
	long_mission(W, 250, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	on.E3, on.E240 = true, true
	W.goals[1].isGoalSatisfied = 1
	W.mission_time = 11.6
	fire(W, "On Mission About To End", {})
	eq(changes(H), "END", "nothing is compared with the mission still on")
	W.in_mission = false
	local before = #W.sexps
	fire(W, "On State End", {})
	eq(events_asked(W, before), 250, "the final look asks about every event")
	eq(changes(H), "END " .. W.goals[1].Name .. ":incomplete>complete:final "
		.. "E3:pending>true:final E240:pending>true:final",
		"after the mission_end record, marked as the final look's")
	local last = H.read_events(0, 1000, { "event" }).events
	eq(last[#last].t, 11.6, "at the mission's last clock reading")
	eq(H.evfile.dirty, false, "and on disk before the debriefing loads")
	-- a debriefing then rewrites what was left open (here: one more event reads true, the goal
	-- reads failed); later state ends must not log that
	on.E5 = true
	W.goals[1].isGoalSatisfied = 0
	before = #W.sexps
	fire(W, "On State End", {})
	fire(W, "On State End", {})
	eq(#W.sexps, before, "one final look a run")
	eq(#H.read_events(0, 1000, { "event", "goal" }).events, 3, "and nothing more logged")
	-- the next run gets its own: the first gameplay frame after the end is a new run
	W.in_mission, W.mission_time = true, 1
	on.E3, on.E240, on.E5 = nil, nil, nil
	W.goals[1].isGoalSatisfied = 2
	frames(H, 1)
	on.E7 = true
	end_the_mission(W)
	local e = H.read_events(0, 1000, { "event" }).events
	eq(e[#e].name .. ":" .. e[#e].was, "E7:pending", "a new run is looked at again at its end")
end)

test("a_final_look_is_taken_only_for_a_run_that_ended_and_was_watched", function(W)
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	-- no pass yet in this run: nothing to compare against
	end_the_mission(W)
	eq(changes(H), "END", "a run the bridge never compared gets no final look")
	-- the run's marker is written where the run is noticed (issue #32 item 9), not by a pass
	eq(#H.read_events(0, 100, { "mission" }).events, 1, "its marker, from the end hook")
	W.in_mission, W.mission_time = true, 11
	frames(H, 1)
	on.E1 = true
	-- a state ends inside the mission (the pause screen closing, say)
	fire(W, "On State End", {})
	eq(changes(H), "END", "a state end inside a mission is not a final look")
	-- the mission is off but never ended (no About To End): not this run's end
	W.in_mission = false
	fire(W, "On State End", {})
	eq(changes(H), "END", "nor one with the mission off and no end seen")
	-- ended but not stopped: no engine path to On State End was found that does this (a failed
	-- load and a standalone's reset close a level bare, but neither gets here with the mission
	-- on); this pins the check of the condition the look was measured under
	W.in_mission = true
	fire(W, "On Mission About To End", {})
	fire(W, "On State End", {})
	eq(changes(H), "END END", "nor one before the mission is stopped")
	W.in_mission = false
	fire(W, "On State End", {})
	eq(changes(H), "END END E1:pending>true:final", "the end itself is")
	eq(H.errors, 0, "no bridge error on the way")
end)

test("a_final_look_needs_the_state_end_hook", function(W)
	-- a build without On State End: as before, nothing looks after the last pass
	local H = boot(W, { hooks = { "On Mission About To End" } })
	W.mission_time = 11; frames(H, 1)
	W.goals[1].isGoalSatisfied = 1
	fire(W, "On Mission About To End", {})
	W.in_mission = false
	eq(W.hooks_added["On State End"], nil, "not subscribed")
	has(H.hooks_status["On State End"], "not found in this build's file", "and bridge_info says so")
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 2)
	eq(changes(H), "END", "no final look, and none made up for on a later frame")
end)

test("a_final_look_compares_goals_when_events_are_not_polled", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })                 -- no poll_events switch
	W.mission_time = 11; frames(H, 1)
	W.goals[1].isGoalSatisfied = 0
	end_the_mission(W)
	eq(changes(H), "END " .. W.goals[1].Name .. ":incomplete>failed:final", "the goal's last change")
	eq(#W.sexps, 0, "and no event sexp")
end)

test("a_final_look_does_not_repeat_the_unwatched_notice", function(W)
	W.events = { stubs.handle({ Name = "Fine" }), stubs.handle({ Name = "Lights Off (Small)" }) }
	W.sexp_fn = function() return false end
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	end_the_mission(W)
	eq(#H.read_events(0, 100, { "events_unwatched" }).events, 1, "said once a run, by the first pass")
	eq(H.errors, 0, "the unreadable event is passed over at the end too")
end)

test("a_final_look_is_never_taken_against_another_missions_lists", function(W)
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	-- the run is left WITHOUT a level close (a debriefing posted from the pause screen): no
	-- About To End, no look, and the debriefing draws frames
	W.in_mission, W.state = false, "GS_STATE_DEBRIEF"
	frames(H, 1)
	-- then another mission is loaded and backed out of at its briefing, which does close a level
	long_mission(W, 3, { E1 = true, E2 = true })
	W.goals[1].isGoalSatisfied = 1
	local before = #W.sexps
	fire(W, "On Mission About To End", {})
	fire(W, "On State End", {})
	eq(#W.sexps, before, "the other mission's events are not asked about")
	eq(changes(H), "END", "and nothing of it is logged against the old run")
end)

test("a_final_look_is_taken_after_pause_popup_and_death_frames_in_the_mission", function(W)
	-- Frames that are in the mission but not gameplay (an advance's pause, a popup, the death
	-- states) must not call the final look off: only a frame OUTSIDE the mission does. Keyed on
	-- the game state instead, it would drop the look from every advance and every death.
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	for _, st in ipairs({ "GS_STATE_GAME_PAUSED", "GS_STATE_DEATH_DIED", "GS_STATE_DEATH_BLEW_UP" }) do
		W.state = st; frames(H, 1)
	end
	frames(H, 1, true)                               -- a popup's frame
	on.E2 = true
	end_the_mission(W)
	eq(changes(H), "END E2:pending>true:final", "the look still runs at the end")
end)

test("an_end_that_names_the_next_mission_first_is_still_the_same_run", function(W)
	-- Issue #32 items 7 and 10: a campaign red alert or skip names the next mission before the
	-- level is closed. That is no new run (its frames and deaths stay in the old one), and the
	-- closeout is logged by the final look, marked as such (owner: "log").
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	W.mission_file = "sm1-02"                  -- named while the old mission still runs
	W.mission_time = 12; frames(H, 1)
	eq(H.run_epoch, 0, "a name alone is no new run")
	eq(#H.read_events(0, 100, { "mission" }).events, 1, "and gets no mission record")
	on.E1, on.E2, on.E3 = true, true, true     -- the closeout
	end_the_mission(W)
	local e = H.read_events(0, 1000, { "event" }).events
	eq(#e, 3, "the closeout is logged")
	eq(e[1].final_look, true, "marked as the final look's")
	eq(H.errors, 0, "and nothing raised on the way")
	W.in_mission = true; W.mission_time = 0.05; frames(H, 1)   -- the next mission's first frame
	eq(H.run_epoch, 1, "is the new run")
end)

test("during_a_handoff_replies_and_contacts_keep_the_old_runs_name", function(W)
	-- QA XA-3, XK-2, XK-3: the campaign names the next mission while the old one still runs.
	local H = boot(W, { hooks = ALL_HOOKS })
	W.player = flyer("Alpha 1", 1)
	W.mission_time = 10; frames(H, 1)
	contact(H, W, flyer("Iota", 2))
	W.mission_file = "sm1-02"; W.mission_time = 10.5; frames(H, 1)
	contact(H, W, flyer("Kappa", 3))
	local s = call(W, H, 1, "state", { ships = false, goals = false, events = false }).result
	eq(s.mission, "sm1-01", "state names the run")
	eq(s.player.collision.other, "Kappa", "a contact after the naming is shown")
	eq(H.last_new_collision.mission, "sm1-01", "and filed under the run")
	frames(H, H.HEARTBEAT_EVERY)               -- a heartbeat written after the naming (QA WP-1)
	eq(heartbeat(W).mission, "sm1-01", "the heartbeat names the run")
	eq(call(W, H, 2, "sitrep").result.mission, "sm1-01", "sitrep too")
	eq(call(W, H, 3, "summary").result.mission, "sm1-01", "and summary")
end)

test("once_the_run_has_ended_replies_name_the_engines_mission", function(W)
	-- QA WP-2: after About To End, with the mission flag still on, a frame of the next mission
	-- can come before its first look; it must not carry the old run's name.
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 10; frames(H, 1)
	W.mission_file = "sm1-02"
	fire(W, "On Mission About To End", {})
	-- read before any frame: the next frame counts the new run, after which both rules agree
	eq(H.run_name(), "sm1-02", "the engine's name once the run has ended")
end)

test("a_mission_left_without_a_level_close_still_ends_its_run", function(W)
	-- QA SL-1, XA-1: a debriefing posted from the pause screen closes no level, so the end hook
	-- never fires; and the next mission's first reading can be later than the old one's last.
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 1.0; frames(H, 1)
	W.in_mission, W.state = false, "GS_STATE_DEBRIEF"; frames(H, 1)   -- the debriefing
	W.mission_file = "sm1-02"; W.in_mission, W.state = true, "GS_STATE_GAME_PLAY"
	W.mission_time = 1.8
	frames(H, 1)
	eq(H.run_epoch, 1, "the next mission is a new run")
	eq(#H.read_events(0, 100, { "mission" }).events, 2, "with its own mission record")
end)

test("a_standalone_sees_the_next_mission_by_its_name_after_the_end", function(W)
	-- A standalone runs no gameplay frames: only hooks look, and only the name tells.
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 30
	fire(W, "On Message Received", { Name = "Hi", Message = "go", SenderString = "Command",
	                                 Builtin = false })
	fire(W, "On Mission About To End", {})
	W.mission_file = "sm1-02"; W.mission_time = 40
	fire(W, "On Message Received", { Name = "Hi", Message = "go", SenderString = "Command",
	                                 Builtin = false })
	eq(H.run_epoch, 1, "a new run")
end)

test("without_the_end_hook_a_new_mission_name_is_a_new_run", function(W)
	-- A build without On Mission About To End: the name is all there is (issue #32 item 7).
	local H = boot(W, { hooks = {} })
	W.mission_time = 11; frames(H, 1)
	W.mission_file = "sm1-02"; W.mission_time = 12; frames(H, 1)
	eq(H.run_epoch, 1, "counted")
	W.mission_time = 13; frames(H, 1)
	eq(H.run_epoch, 1, "once")
end)

test("a_second_level_close_after_a_final_look_compares_nothing", function(W)
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	end_the_mission(W)
	-- no frame at all, then a load that fails: the lists are another mission's
	long_mission(W, 3, { E1 = true })
	local before = #W.sexps
	fire(W, "On Mission About To End", {})
	fire(W, "On State End", {})
	eq(#W.sexps, before, "one final look a run, whatever is loaded since")
	eq(changes(H), "END END", "nothing logged")
end)

test("a_final_look_that_raises_is_counted_written_and_not_taken_again", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 11; frames(H, 1)
	local open = W.goals[1]
	W.goals = { stubs.handle({ Name = "Seen", isGoalSatisfied = 1 }),
	            setmetatable({}, { __index = function() stubs.real_error("goal gone") end }) }
	local errors = H.errors
	end_the_mission(W)
	eq(H.errors, errors + 1, "counted, not raised into the engine")
	eq(H.evfile.dirty, false, "what it logged before raising is on disk")
	eq(#H.read_events(0, 100, { "final_look" }).events, 0, "a look that broke off leaves no record of one")
	eq(H.read_events(0, 100, { "bridge_fault" }).events[1].where, "look", "but one of the fault")
	W.goals = { open }
	open.isGoalSatisfied = 0
	fire(W, "On State End", {})
	eq(H.errors, errors + 1, "and it is not taken again")
	eq(#H.read_events(0, 100, { "goal" }).events, 1, "so a debriefing's rewrite is not logged")
end)

test("an_advance_that_runs_into_a_missions_end_carries_the_final_looks_record", function(W)
	W.events = { stubs.handle({ Name = "Finish" }) }
	local on = false
	W.sexp_fn = function(text) return on and string.find(text, "is-event-true", 1, true) ~= nil end
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 5; frames(H, 1)
	send(W, 1, "advance", { seconds = 60, interrupts = { "event" }, pause_after = false })
	frames(H, 1)
	on = true
	W.mission_time = 5.4
	end_the_mission(W)
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "mission_end", "the end is why it stopped, not the record")
	eq(r.interrupt.name, "Finish", "the final look's record is shown as what it was waiting for")
	eq(r.interrupt.final_look, true, "marked as such")
	eq(r.event_counts.event, 1, "and is in its digest")
end)

test("the_event_log_is_copied_to_disk_in_chunks", function(W)
	local H = boot(W)
	H.EVFILE_CHUNK, H.EVFILE_MAX_CHUNKS = 2, 3
	local function lines(name)
		local out = {}
		for l in string.gmatch(cache(W)[name] or "", "[^\n]+") do out[#out + 1] = json.decode(l) end
		return out
	end
	local before = H.evlog.next - 1               -- boot's own records (states) come first
	H.log_event("message", { text = "a" })
	frames(H, 1)
	truthy(cache(W)["events-0000.txt"], "chunk written within the second")
	for n = 1, 8 do H.log_event("message", { text = "m" .. n }) end
	local c0, c1, c2 = lines("events-0000.txt"), lines("events-0001.txt"), lines("events-0002.txt")
	eq(#c0, 2, "a full chunk holds exactly EVFILE_CHUNK records"); eq(#c1, 2, "so does the next")
	eq(c1[2].i, c0[2].i + 2, "consecutive records, in order")
	eq(#c2, 1, "the last file holds one record...")
	eq(c2[1].k, "events_on_disk_full", "...saying the copy stops there (WP-3)")
	eq(cache(W)["events-0003.txt"], nil, "no file past the cap")
	eq(H.evfile.full, true, "copying stopped at the cap")
	eq(H.evfile.written, 5, "written counts what is on disk")
	truthy(H.evlog.next - 1 > before + 4, "the live log keeps logging")
end)
test("trace_writes_one_checkpoint_per_mission_second", function(W)
	local H = boot(W)
	H.TRACE_CHUNK = 2
	frames(H, 3)
	eq(H.trace.n, 1, "one checkpoint for second 10")
	local lines = cache(W)["trace-0000.txt"]
	truthy(lines, "trace file written")
	local cp = json.decode(string.match(lines, "^[^\n]+"))
	eq(cp.k, 10, "second"); eq(cp.n, 2, "ships"); truthy(cp.ships["Iota"], "per-ship hash")
	local before = cp.h
	W.mission_time = 11
	frames(H, 1)
	W.mission_time = 12
	W.ships[2].Position = { x = 1, y = 2, z = 3.3 }
	frames(H, 1)
	eq(H.trace.n, 3, "three checkpoints")
	-- issue #14: the new chunk waits for a real second (two mission seconds took 0.04 s here)
	eq(cache(W)["trace-0001.txt"], nil, "not written within the same real second")
	W.real_frametime = 1.0
	frames(H, 1)
	truthy(cache(W)["trace-0001.txt"], "second chunk")
	local cp3 = json.decode(string.match(cache(W)["trace-0001.txt"], "^[^\n]+"))
	truthy(cp3.h ~= before, "a moved ship changes the hash")
	eq(cp3.ships["Alpha 1"], cp.ships["Alpha 1"], "an unmoved ship keeps its hash")
	local st = call(W, H, 1, "trace_status").result
	eq(st.checkpoints, 3, "status count"); eq(st.chunks, 2, "chunks"); eq(st.last.k, 12, "last")
	truthy(H.hash("abc") ~= H.hash("abd"), "and tells texts apart")
end)

test("disk_copies_are_written_by_the_real_clock_not_each_mission_second", function(W)
	-- issue #14: under time compression many mission seconds pass in one real second; each write
	-- rewrites the whole chunk, so they are paced by real time
	local H = boot(W)
	frames(H, 1)                                     -- the first frame writes both copies
	local trace0, events0 = cache(W)["trace-0000.txt"], cache(W)["events-0000.txt"]
	for t = 11, 40 do                                -- 30 mission seconds in 0.6 real seconds
		W.mission_time = t
		H.log_event("message", { name = "m" .. t })
		frames(H, 1)
	end
	eq(H.trace.n, 31, "a checkpoint for every mission second")
	eq(cache(W)["trace-0000.txt"], trace0, "the trace file is not rewritten within the second")
	eq(cache(W)["events-0000.txt"], events0, "nor the events file")
	W.real_frametime = 1.0
	frames(H, 1)
	local lines = 0
	for _ in string.gmatch(cache(W)["trace-0000.txt"], "\n") do lines = lines + 1 end
	eq(lines, 31, "a real second later every checkpoint is on disk")
	truthy(string.find(cache(W)["events-0000.txt"], '"m40"', 1, true), "and every record")
end)

test("a_state_change_writes_the_trace_checkpoints_still_waiting", function(W)
	-- issue #14: leaving gameplay must not leave the last checkpoints only in memory
	local H = boot(W)
	frames(H, 1)
	W.mission_time = 11
	frames(H, 1)
	truthy(not H.trace.saved, "the second checkpoint waits")
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 1)
	eq(H.trace.saved, true, "written at the state change")
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "both checkpoints in the file (QA TA14-10)")
end)

-- one checkpoint first, then one waiting: the state every test below starts from
local function one_waiting(H, W)
	frames(H, 1)                                     -- second 10, written by the first frame
	W.mission_time = 11
	frames(H, 1)                                     -- second 11, waiting for the paced write
	eq(lines_in(cache(W)["trace-0000.txt"]), 1, "the second checkpoint waits")
end

test("a_popup_over_gameplay_does_not_hold_back_the_trace", function(W)
	-- issue #14 QA TA14-1, CR14-2, XFA-1, SL-2: dialog frames run no observe_frame
	local H = boot(W)
	one_waiting(H, W)
	W.real_frametime = 1.0
	frames(H, 1, true)
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "written on a popup frame a real second later")
end)

test("a_failing_trace_write_is_retried_once_a_real_second_not_per_checkpoint", function(W)
	-- QA CR14-3, XFA-3, TA14-2: a full chunk is tried once when it fills, then by the pacing
	local H = boot(W)
	H.TRACE_CHUNK = 4
	local tries, real_open = 0, cf.openFile
	cf.openFile = function(name, mode, path)
		if string.match(name, "^trace%-") then tries = tries + 1 return nil end
		return real_open(name, mode, path)
	end
	frames(H, 1)                                     -- the first paced write: tried once
	for k = 11, 16 do W.mission_time = k frames(H, 1) end   -- 7 checkpoints, 0.14 real s
	cf.openFile = real_open
	-- the first frame's state change and its paced write, then the chunk filling; none for each
	-- checkpoint after it (before the fix, three more)
	eq(tries, 3, "no write per checkpoint once the chunk is full")
end)

test("the_stop_s_look_writes_the_waiting_checkpoints_and_says_so", function(W)
	-- QA TA14-3, CR14-6, XFA-5
	local H = boot(W)
	one_waiting(H, W)
	H.in_dialog = true
	local r = H.handlers.closing_look()
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "written by the look")
	eq(r.trace_saved, true, "and reported")
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if string.match(name, "^trace%-") then return nil end
		return real_open(name, mode, path)
	end
	W.mission_time = 12
	frames(H, 1)
	eq(H.handlers.closing_look().trace_saved, false, "a failed trace write is reported")
	cf.openFile = real_open
end)

test("mission_end_writes_the_waiting_checkpoints", function(W)
	-- QA TA14-4, SL-4
	local H = boot(W, { hooks = ALL_HOOKS })
	one_waiting(H, W)
	fire(W, "On Mission About To End", {})
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "on disk before any further frame")
end)

test("a_lua_command_writes_the_disk_copies_first", function(W)
	-- QA SL-1: an engine-raised error in agent Lua ends the session past pcall
	cache(W)["allow_eval"] = ""
	local H = boot(W)
	one_waiting(H, W)
	H.log_event("message", { name = "last words" })
	local r = call(W, H, 1, "lua", { code = "return 1" })
	eq(r.result.value, "1", "ran")
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "the trace was written before it ran")
	truthy(string.find(cache(W)["events-0000.txt"], "last words", 1, true), "and the events")
end)

test("a_frame_that_raises_still_gets_its_paced_write", function(W)
	-- QA FR14-1: the paced write has its own pcall in H.frame
	local H = boot(W)
	one_waiting(H, W)
	local real = H.state_name
	H.state_name = function() local t = nil return t.x end   -- a runtime error, not error()
	W.real_frametime = 1.0
	frames(H, 1)
	H.state_name = real
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "written though the frame body raised")
end)

test("an_eval_mode_sexp_writes_the_disk_copies_first", function(W)
	-- QA FR14-2: eval and number modes run action operators too
	local H = boot(W)
	one_waiting(H, W)
	call(W, H, 1, "sexp", { expr = "( true )" })
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "written before the sexp ran")
end)

test("a_full_chunk_is_tried_again_before_its_checkpoints_are_dropped", function(W)
	-- QA WP14-1: at 64x a chunk reaches twice its size before any paced retry
	local H = boot(W)
	H.TRACE_CHUNK = 4
	frames(H, 1)
	local fail, real_open = true, cf.openFile
	cf.openFile = function(name, mode, path)
		if fail and string.match(name, "^trace%-") then fail = false return nil end
		return real_open(name, mode, path)
	end
	for k = 11, 18 do W.mission_time = k frames(H, 1) end    -- the fill write fails once
	cf.openFile = real_open
	eq(H.evlog.counts.trace_write_failed, nil, "nothing dropped: the retry at 2x landed")
	eq(H.trace.n, 9, "every checkpoint kept")
end)

test("the_stop_s_look_writes_the_copies_even_when_the_engine_looks_itself", function(W)
	-- QA WP14-9: from unpaused gameplay with both hooks the look returns early
	local H = boot(W, { hooks = ALL_HOOKS })
	one_waiting(H, W)
	local r = H.handlers.closing_look()
	eq(r.looked, false, "the engine's own look")
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "the waiting checkpoint written anyway")
end)

test("trace_status_counts_what_is_on_disk", function(W)
	-- QA TA14-7, XFA-2, CR14-4, SL-3: checkpoints taken vs on disk
	local H = boot(W)
	one_waiting(H, W)
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if string.match(name, "^trace%-") then return nil end
		return real_open(name, mode, path)
	end
	local st = H.handlers.trace_status()
	eq(st.checkpoints, 2, "two taken"); eq(st.on_disk, 1, "one on disk while the write fails")
	cf.openFile = real_open
	st = H.handlers.trace_status()
	eq(st.on_disk, 2, "the query writes the waiting one")
end)

test("an_events_chunk_that_keeps_failing_drops_at_twice_its_size", function(W)
	-- QA XFA-4: the paced write alone let a busy real second grow it further
	local H = boot(W)
	H.EVFILE_CHUNK = 3
	frames(H, 1)
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if string.match(name, "^events%-") then return nil end
		return real_open(name, mode, path)
	end
	for n = 1, 9 do H.log_event("message", { name = "m" .. n }) end
	cf.openFile = real_open
	truthy(#H.evfile.lines < 2 * H.EVFILE_CHUNK + 1, "never past twice the chunk")
	truthy(H.evlog.counts.events_write_failed, "the loss is logged")
end)

test("trace_stops_at_its_file_cap_and_says_so", function(W)
	local H = boot(W)
	H.TRACE_CHUNK, H.TRACE_MAX_CHUNKS = 1, 2
	for t = 10, 14 do W.mission_time = t frames(H, 1) end
	eq(H.trace.full, true, "full"); eq(H.trace.n, 2, "kept two")
	eq(cache(W)["trace-0002.txt"], nil, "no third file")
end)

test("wait_replies_on_the_first_frame_its_condition_holds", function(W)
	local H = boot(W)
	send(W, 1, "wait", { kind = "mission_time", value = 15 })
	frames(H, 3)
	eq(reply(W, 1), nil, "not yet")
	W.mission_time = 15
	frames(H, 1)
	local r = reply(W, 1)
	eq(r.result.met, true, "met"); eq(r.result.t, 15, "at the time"); eq(r.result.frame, 4, "frame")
	eq(r.at.frame, 1, "taken on the first frame")
	r = call(W, H, 2, "wait", { kind = "mission_time", value = 1 })
	eq(r.result.met, true, "already met: replies at once")
	r = call(W, H, 3, "wait", { kind = "bogus" })
	eq(r.ok, false, "a bad kind is refused at once")
end)

test("wait_cancel_drops_the_wait", function(W)
	local H = boot(W)
	send(W, 1, "wait", { kind = "mission_time", value = 100 })
	frames(H, 1)
	local r = call(W, H, 2, "wait_cancel", { seq = 1 })
	eq(r.result.cancelled, true, "cancelled")
	frames(H, 2)
	eq(#H.timers, 0, "timer gone"); eq(reply(W, 1), nil, "a cancelled wait never replies")
	eq(call(W, H, 3, "wait_cancel", { seq = 1 }).result.cancelled, false, "nothing left to cancel")
end)

test("advance_runs_for_its_seconds_then_pauses", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 2 })
	frames(H, 1)
	W.mission_time = 11
	frames(H, 1)
	eq(reply(W, 1), nil, "still running")
	W.mission_time = 12
	frames(H, 1)
	eq(W.posted[#W.posted], "GS_EVENT_PAUSE_GAME", "pause posted at the time")
	eq(reply(W, 1), nil, "replies once the pause shows")
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "time", "why"); eq(r.paused, true, "paused")
	eq(r.ran_seconds, 2, "ran"); eq(r.frames, 2, "gameplay frames after the start")
	eq(r.mission_time, 12, "time"); eq(r.player.name, "Alpha 1", "player")
	eq(type(r.cover.hooks), "table", "and what its events rest on"); eq(r.cover.mp, "SINGLEPLAYER", "mp")
	eq(H.advancing, nil, "finished")
end)

test("advance_from_pause_resumes_first", function(W)
	W.state = "GS_STATE_GAME_PAUSED"
	local H = boot(W)
	send(W, 1, "advance", { seconds = 1, pause_after = false })
	frames(H, 1)
	eq(W.posted[#W.posted], "GS_EVENT_PREVIOUS_STATE", "resume posted")
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 1)
	W.mission_time = 11
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "time", "why"); eq(r.paused, false, "left running when asked")
end)

test("advance_gives_up_when_the_game_will_not_resume", function(W)
	W.state = "GS_STATE_GAME_PAUSED"
	local H = boot(W)
	H.ADVANCE_RESUME_FRAMES = 3
	send(W, 1, "advance", { seconds = 1 })
	frames(H, 5)
	eq(reply(W, 1).result.stopped_because, "could_not_resume", "bounded")
end)

test("advance_stops_on_an_interrupt_and_reports_what_happened", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	send(W, 1, "advance", { seconds = 60, interrupts = { "death:iota" }, pause_after = false })
	frames(H, 1)
	local leo = flyer("Leo", 3)
	fire(W, "On Ship Death Started", { Ship = leo })
	frames(H, 1)
	eq(reply(W, 1), nil, "another ship's death does not stop it")
	fire(W, "On Ship Death Started", { Ship = W.ships[2] })
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.stopped_because, "interrupt", "why"); eq(r.interrupt.ship, "Iota", "which")
	eq(r.event_counts.death, 2, "counts"); eq(#r.events, 2, "digest")
	eq(r.cursor, H.evlog.next, "a digest that was not cut: the cursor is the log's end")
	eq(next(H.watchers), nil, "watcher removed")
end)

-- ---- QA round 1 (PR #1): state lifetime of claims, deadlines, holds, hits -----------------------
test("claims_are_counted_live_and_a_cancelled_wait_frees_its_claim", function(W)
	local H = boot(W)
	H.CLAIMS_MAX = 3
	send(W, 1, "wait", { kind = "mission_time", value = 999 })
	frames(H, 1)
	for seq = 2, 4 do call(W, H, seq, "sync") end
	truthy(H.claims[1], "three replies later the waiting claim is still there")
	eq(H.claims_n, 1, "only the live claim is counted")
	call(W, H, 5, "wait_cancel", { seq = 1 })
	frames(H, 1)
	eq(H.claims[1], nil, "a cancelled wait frees its claim"); eq(H.claims_n, 0, "count back to 0")
end)

test("a_wait_whose_caller_is_gone_expires_in_the_bridge", function(W)
	local H = boot(W)
	send(W, 1, "wait", { kind = "mission_time", value = 999, deadline_sec = 0.05 })
	frames(H, 2)
	eq(reply(W, 1), nil, "before the deadline it waits")
	frames(H, 3)                                    -- 0.02 s of real time per frame
	local r = reply(W, 1)
	truthy(r and not r.ok, "an expiry reply"); has(r.error, "expired", "says why")
	eq(next(H.waits), nil, "the wait is gone"); eq(H.evlog.counts.expired, 1, "and logged")
end)

test("an_until_only_advance_whose_caller_is_gone_expires", function(W)
	local H = boot(W)
	send(W, 1, "advance", { ["until"] = { kind = "mission_time", value = 999 },
	                        deadline_sec = 0.05, pause_after = false })
	frames(H, 6)
	local r = reply(W, 1)
	truthy(r and r.ok, "a reply"); eq(r.result.stopped_because, "expired", "why")
	eq(H.advancing, nil, "the latch is released")
end)

test("player_hit_stops_on_the_hit_frame_and_never_on_an_earlier_hit", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local mara = flyer("Mara 1", 7)
	local function hit()
		fire(W, "On Ship Damage", { Target = W.player, Attacker = mara, Source = shot(mara),
		                            SourceKind = "NON_BEAM_WEAPON", HullDamage = 2, ShieldDamage = 0,
		                            LethalHit = false })
	end
	W.mission_time = 10.2
	hit()                                           -- before the advance, same second
	send(W, 1, "advance", { seconds = 60, interrupts = { "player_hit" }, pause_after = false })
	frames(H, 2)
	W.mission_time = 11.1                           -- the old window flushes at this second
	frames(H, 2)
	eq(reply(W, 1), nil, "a hit from before the advance never stops it")
	hit()
	frames(H, 1)
	local r = reply(W, 1)
	truthy(r, "stopped on the frame of the hit, not at the next second")
	eq(r.result.interrupt.k, "player_hit", "why"); eq(r.result.interrupt.hit.target, "Alpha 1", "hit")
end)

test("a_running_advance_is_named_and_can_be_cancelled_without_its_seq", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 60, pause_after = false })
	frames(H, 1)
	local r = call(W, H, 2, "advance", { seconds = 5 })
	has(r.error, "seq 1", "the refusal names the running advance")
	eq(call(W, H, 3, "advance_cancel", {}).result.cancelled, true, "no seq: the running one")
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "cancelled", "it stops")
end)

test("advance_counts_records_pushed_out_of_the_ring", function(W)
	local H = boot(W)
	H.EVENT_CAP = 3
	send(W, 1, "advance", { seconds = 60, pause_after = false })
	frames(H, 1)
	for n = 1, 10 do H.log_event("message", { text = "m" .. n }) end
	call(W, H, 2, "advance_cancel", { seq = 1 })
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.event_counts.message, 10, "all ten, not the three still kept")
	eq(r.events_dropped, true, "and the reply says records of this advance were pushed out")
	eq(#r.events, 3, "the digest is what is still kept")
	eq(r.events_truncated, false, "nothing after it"); eq(r.cursor, H.evlog.next, "so the cursor is the end")
end)

test("an_advance_stopped_by_an_error_asks_for_a_pause", function(W)
	local H = boot(W)
	send(W, 1, "advance", { ["until"] = { kind = "mission_time", value = 999 } })
	frames(H, 1)
	local before = #W.posted
	H.handlers.check = function() stubs.real_error("boom") end
	frames(H, 1)
	local r = reply(W, 1)
	eq(r.kind, "script_error", "an error reply"); has(r.error, "pause was requested", "says so")
	eq(W.posted[#W.posted], "GS_EVENT_PAUSE_GAME", "the game is asked to pause")
	truthy(#W.posted > before, "posted after the error"); eq(H.advancing, nil, "latch released")
end)

test("a_command_taken_under_a_popup_is_stamped_and_held_for_a_popup", function(W)
	local H = boot(W)
	send(W, 1, "sync")
	frames(H, 1, true)
	eq(reply(W, 1).at.dialog, true, "the stamp says it was taken under a popup")
	send_held(W, 2, "sync", { dialog = true, epoch = 0 })
	frames(H, 3)
	eq(reply(W, 2), nil, "gameplay frames do not release it")
	frames(H, 1, true)
	truthy(reply(W, 2), "a popup frame does")
end)

test("a_hold_from_a_run_already_left_is_released_at_once", function(W)
	local H = boot(W)
	H.run_epoch = 1
	send_held(W, 1, "sync", { t = 50, epoch = 0 })
	frames(H, 1)
	truthy(reply(W, 1), "its moment is gone, so it runs instead of blocking the queue")
	send(W, 2, "sync")
	frames(H, 1)
	truthy(reply(W, 2), "and the next command is not stuck behind it")
end)

test("small_damage_adds_up_and_is_rounded_only_on_output", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	for _ = 1, 10 do
		fire(W, "On Ship Damage", { Target = W.player, SourceKind = "SHOCKWAVE", HullDamage = 0.04,
		                            ShieldDamage = 0.13 })
	end
	local row = call(W, H, 1, "damage", {}).result.rows[1]
	eq(row.hull, 0.4, "ten hits of 0.04"); eq(row.shield, 1.3, "ten hits of 0.13")
end)

test("lua_is_reseeded_on_each_mission_load", function(W)
	local H = boot(W, { seed = 1234, hooks = ALL_HOOKS })
	local first = math.random(1000000)
	math.random(); math.random()
	fire(W, "On Load Complete", {})
	eq(math.random(1000000), first, "the next mission draws what a fresh launch drew")
	eq(H.evlog.counts.lua_seeded, 1, "and the reseed is logged")
end)

test("a_failed_event_write_keeps_the_chunk_for_the_next_try", function(W)
	local H = boot(W)
	H.EVFILE_CHUNK = 2
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if name == "events-0000.txt.tmp" then return nil end
		return real_open(name, mode, path)
	end
	H.log_event("message", { text = "a" })
	H.log_event("message", { text = "b" })
	H.flush_evfile()                                -- the per-second flush, write still failing
	eq(H.evfile.chunk, 0, "a chunk whose write failed is not left behind")
	truthy(H.evfile.dirty, "still to be written")
	cf.openFile = real_open
	H.flush_evfile()
	truthy(cache(W)["events-0000.txt"], "written on the next try")
	eq(H.evfile.chunk, 1, "then left behind")
end)

-- ---- QA round 3 (fix-round seat FR1) ------------------------------------------------------------
-- A wall clock the test moves: time.getCurrentTime(), as the engine gives it.
local function wall_clock(W, start)
	W.clock = start or 100
	time = { getCurrentTime = function()
		return stubs.handle({ getSeconds = function() return W.clock end })
	end }
end

test("pacing_follows_the_engine_s_own_clock", function(W)
	-- QA TA14-6, SL-4: production reads time.getCurrentTime, not summed frame times
	local H = boot(W)
	wall_clock(W, 100)
	W.real_frametime = 5.0                           -- stale frame times must not pace it
	one_waiting(H, W)
	frames(H, 3)
	eq(lines_in(cache(W)["trace-0000.txt"]), 1, "the wall clock has not moved: still waiting")
	W.clock = 101
	frames(H, 1)
	eq(lines_in(cache(W)["trace-0000.txt"]), 2, "a real second on the wall clock writes it")
	time = nil
end)


test("deadlines_follow_the_wall_clock_not_summed_frame_times", function(W)
	local H = boot(W)
	wall_clock(W)
	W.real_frametime = 5.0               -- paused frames repeat a stale frame time (FR1-1)
	send(W, 1, "wait", { kind = "mission_time", value = 999, deadline_sec = 10 })
	frames(H, 6)
	eq(reply(W, 1), nil, "30 s of summed frame time is not 10 s of wall time")
	W.clock = 111
	frames(H, 1)
	has(reply(W, 1).error, "expired", "the wall clock passing the deadline ends it")
	time = nil
end)

test("a_held_command_whose_caller_is_gone_is_dropped_with_a_reply", function(W)
	local H = boot(W)
	wall_clock(W)
	send_held(W, 1, "sync", { t = 999, deadline_sec = 5 })
	send(W, 2, "sync")
	frames(H, 2)
	eq(reply(W, 2), nil, "the command behind it waits")
	W.clock = 106
	frames(H, 1)
	local r = reply(W, 1)
	truthy(r and not r.ok, "a refusal for the dropped command"); has(r.error, "expired", "why")
	eq(cache(W)["cmd-000001.json"], nil, "its file is gone")
	truthy(reply(W, 2), "and the channel moves on")
	eq(H.evlog.counts.hold_expired, 1, "logged")
	time = nil
end)

test("a_late_release_is_logged", function(W)
	local H = boot(W)
	H.run_epoch = 1
	send_held(W, 1, "sync", { t = 50, epoch = 0 })
	frames(H, 1)
	truthy(reply(W, 1), "released")
	eq(H.evlog.counts.hold_released_late, 1, "and the release is in the log (FR1-4)")
end)

test("a_dialog_hold_also_releases_once_its_time_has_passed", function(W)
	local H = boot(W)
	W.mission_time = 4
	send_held(W, 1, "sync", { dialog = true, t = 5, epoch = 0 })
	frames(H, 2)
	eq(reply(W, 1), nil, "before its time, on gameplay frames, it waits for a popup")
	W.mission_time = 5.2
	frames(H, 1)
	truthy(reply(W, 1), "a stale dialog flag cannot stall it past its time (FR1-7)")
end)

test("damage_from_before_an_advance_is_counted_apart", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 10.2
	fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 1,
	                            ShieldDamage = 0 })
	send(W, 1, "advance", { seconds = 60, pause_after = false })
	frames(H, 1)
	W.mission_time = 11.1                           -- second 10's window is logged now
	frames(H, 1)
	call(W, H, 2, "advance_cancel", { seq = 1 })
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.event_counts.damage, nil, "not this advance's damage (FR1-3)")
	eq(r.damage_carried_in, 1, "reported as carried in")
end)

test("waits_and_advances_count_damage_from_when_the_bridge_takes_them", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local function hit()
		fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 1,
		                            ShieldDamage = 0 })
	end
	hit(); hit()
	send(W, 1, "wait", { kind = "damage", value = {} })   -- no since: from now (FR1-9)
	frames(H, 2)
	eq(reply(W, 1), nil, "earlier hits do not meet it")
	hit()
	frames(H, 1)
	eq(reply(W, 1).result.detail.hit.n, 3, "the next hit does")
	H.collisions_total = 4
	send(W, 2, "wait", { kind = "collision", value = "now" })
	frames(H, 2)
	eq(reply(W, 2), nil, "earlier contacts do not meet it")
	H.collisions_total = 5
	frames(H, 1)
	truthy(reply(W, 2), "the next contact does")
end)

test("a_write_that_keeps_failing_does_not_grow_the_copy_without_bound", function(W)
	local H = boot(W)
	H.EVFILE_CHUNK = 2
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if string.match(name, "^events%-") then return nil end
		return real_open(name, mode, path)
	end
	for n = 1, 6 do
		H.log_event("message", { text = "m" .. n })
		H.flush_evfile()                            -- the per-second flush, still failing
	end
	truthy(#H.evfile.lines <= 4, "the chunk moved on at twice its size (FR1-6)")
	truthy(H.evlog.counts.events_write_failed, "and the loss is logged")
	cf.openFile = real_open
end)

test("an_advance_error_while_pausing_posts_no_second_pause", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 0.001 })
	frames(H, 1)
	W.mission_time = 11
	frames(H, 1)                                    -- time is up: a pause is posted
	local posted = #W.posted
	H.read_events = function() stubs.real_error("boom") end
	frames(H, 70)                                   -- the pause never shows; finish raises
	eq(reply(W, 1).kind, "script_error", "an error reply")
	eq(#W.posted, posted, "no second pause on top of the first (FR1-8)")
end)

-- ---- QA round 5 (fix-round seat FR2) ------------------------------------------------------------
test("a_hook_before_the_new_runs_first_frame_does_not_count_the_run_twice", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 20
	frames(H, 1)
	fire(W, "On Mission About To End", {})          -- restart at t = 20
	W.mission_time = 0.05                           -- the new run's first simulated frame...
	fire(W, "On Message Received", { Name = "Hi", Message = "go", SenderString = "Command",
	                                 Builtin = false })   -- ...fires a hook before On Frame
	frames(H, 1)
	eq(H.run_epoch, 1, "one new run, not two (FR2-1)")
	eq(#H.read_events(0, 100, { "mission" }).events, 2, "and a mission record for it")
	-- issue #31 item 3: the run's first frame reads 0 when a hook noticed the run first, as it
	-- does when the frame notices it (frame_holds_count_frames_within_the_current_run)
	eq(H.run_frames(), 0, "first frame of a hook-noticed run")
end)

test("a_restarted_run_s_first_hook_record_comes_after_its_mission_record", function(W)
	-- issue #32 item 9: the marker is written where the run is noticed, so a reader that splits
	-- the log at "mission" records files the first-frame record under the new run.
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 20
	frames(H, 2)
	W.mission_time = 0.05                         -- restart; the first simulated frame...
	fire(W, "On Message Received", { Name = "Hi", Message = "go", SenderString = "Command",
	                                 Builtin = false })   -- ...fires a hook before On Frame
	frames(H, 1)
	local kinds = {}
	for _, r in ipairs(H.read_events(0, 100, { "mission", "message" }).events) do
		kinds[#kinds + 1] = r.k .. (r.epoch and ("@" .. r.epoch) or "")
	end
	eq(table.concat(kinds, ","), "mission@0,mission@1,message", "new run's marker before its record")
end)

test("the_heartbeat_of_a_restart_frame_names_the_new_run", function(W)
	-- issue #31 QA XFA-2: written before the frame's count and run check, the heartbeat paired
	-- the new mission clock with the old run's epoch and frame count.
	local H = boot(W)
	H.HEARTBEAT_EVERY = 1
	W.mission_time = 20
	frames(H, 30)
	W.mission_time = 0.05                           -- a restart the frame notices
	frames(H, 1)
	local hb = heartbeat(W)
	eq(hb.run_epoch, 1, "new run")
	eq(hb.run_frames, 0, "its first frame")
end)

test("a_run_with_no_counted_frame_reads_zero_frames_not_minus_one", function(W)
	-- issue #31 QA CR-1/SL-2/XFA-1: a hook notices the run and no counted frame follows (a
	-- standalone, or a popup frame first).
	local H = boot(W, { hooks = ALL_HOOKS })
	fire(W, "On Message Received", { Name = "Hi", Message = "go", SenderString = "Command",
	                                 Builtin = false })
	eq(H.run_frames(), 0, "no frame of the run counted yet")
	frames(H, 1, true)
	eq(H.run_frames(), 0, "a popup frame counts none")
end)

test("closing_look_runs_in_gameplay_when_the_engine_s_own_look_cannot", function(W)
	-- QA FR-4(c): each part of the gate. A popup over gameplay, or a build without the hooks,
	-- gets no final look from the engine, so the stop looks itself.
	for _, case in ipairs({ { dialog = true, hooks = ALL_HOOKS }, { dialog = false, hooks = {} } }) do
		local on = {}
		long_mission(W, 3, on)
		local H = boot(W, { poll_events = true, hooks = case.hooks })
		W.state, W.mission_time = "GS_STATE_GAME_PLAY", 11
		frames(H, 1)
		on.E1 = true
		H.in_dialog = case.dialog
		eq(H.handlers.closing_look().looked, true, "looked")
	end
end)

test("an_event_name_the_engine_would_cut_short_is_unwatched", function(W)
	-- QA FR-1: get_sexp cuts a quoted token to 31 bytes; 31 is read, 32 is not.
	W.events = { stubs.handle({ Name = string.rep("a", 31) }),
	             stubs.handle({ Name = string.rep("b", 32) }) }
	local texts = {}
	W.sexp_fn = function(text) texts[#texts + 1] = text return false end
	local H = boot(W, { poll_events = true })
	W.mission_time = 11
	frames(H, 1)
	for _, t in ipairs(texts) do truthy(not string.find(t, "bbb", 1, true), "the long name unsent") end
	truthy(#texts > 0, "the 31-byte name is read")
	local u = H.read_events(0, 100, { "events_unwatched" }).events
	eq(#u, 1, "one unwatched"); eq(u[1].name, string.rep("b", 32), "the 32-byte one")
end)

test("a_ship_named_with_eval_is_checked_without_the_gate", function(W)
	-- QA FR-4(d): destroyed/departed are fixed operators with a quoted name too (CR-5)
	W.registry[#W.registry + 1] = stubs.handle({ Name = "Evaluator 1" })
	local H = boot(W)
	local r = call(W, H, 1, "check", { kind = "destroyed", value = "Evaluator 1" })
	eq(r.ok, true, "checked without allow_eval")
	eq(W.sexps[#W.sexps], "( is-destroyed-delay 0 !Evaluator 1! )", "the fixed operator")
end)

test("a_death_on_a_new_run_s_first_frame_keeps_its_reason", function(W)
	-- QA FR-4(a)/SL-5: the reset is where the run is noticed, not at its first pass
	local H = boot(W, { hooks = ALL_HOOKS, poll_events = true })
	W.mission_time = 20
	frames(H, 2)
	H.termination = "mission_end"
	W.mission_time = 0.05                             -- restart; a death before any frame of it
	fire(W, "On Ship Death Started", { Ship = W.player, Killer = shot(flyer("Mara 1", 7)) })
	frames(H, 1)                                      -- the new run's first pass
	eq(H.termination, "player_died", "this run's reason, not the old one's or none")
end)

test("a_restart_files_the_old_run_s_damage_before_its_marker", function(W)
	-- QA FR-4(b)/SL-10
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 20
	frames(H, 2)
	local mara = flyer("Mara 1", 7)
	fire(W, "On Ship Damage", { Target = W.player, Attacker = mara, Source = shot(mara),
	                            SourceKind = "NON_BEAM_WEAPON", HullDamage = 5, ShieldDamage = 2,
	                            LethalHit = false })
	W.mission_time = 0.05
	frames(H, 1)
	local kinds = {}
	for _, r in ipairs(H.read_events(0, 100, { "mission", "damage" }).events) do
		kinds[#kinds + 1] = r.k
	end
	eq(table.concat(kinds, ","), "mission,damage,mission", "old damage before the new marker")
end)

test("quit_from_the_pause_screen_looks_first", function(W)
	-- QA FR-7: the quit closes no mission from there either
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11
	frames(H, 1)
	on.E1 = true
	W.state = "GS_STATE_GAME_PAUSED"
	call(W, H, 5, "quit", {})
	eq(#H.read_events(0, 100, { "closing_look" }).events, 1, "looked")
	eq(#W.posted, 1, "and quit")
end)

local function paused_with_a_change(W, extra)
	local on = {}
	long_mission(W, 3, on)
	local sw = { poll_events = true, hooks = ALL_HOOKS }
	for k, v in pairs(extra or {}) do sw[k] = v end
	local H = boot(W, sw)
	W.mission_time = 11
	frames(H, 1)
	on.E1 = true
	W.state = "GS_STATE_GAME_PAUSED"
	return H
end

test("closing_look_says_when_the_on_disk_log_is_full", function(W)
	-- issue #32 QA FR2-3(a)/FR2-4
	local H = paused_with_a_change(W)
	H.evfile.full = true
	local r = call(W, H, 5, "closing_look", {}).result
	eq(r.full, true, "full"); eq(r.saved, false, "not saved")
end)

test("closing_look_that_raises_says_failed", function(W)
	-- QA FR2-3(b): the field stop's reply reads
	local H = paused_with_a_change(W)
	H.goal_text = function() local t = nil; return t.boom end      -- a runtime error, not error()
	local r = call(W, H, 5, "closing_look", {}).result
	eq(r.looked, false, "not looked"); has(r.failed, "a nil value")
	-- QA WP-1: `checks` takes a closing_look record as "looked at to the end", so a look that
	-- raised must leave none
	eq(#H.read_events(0, 100, { "closing_look" }).events, 0, "and no record that vouches for it")
end)

test("quit_still_quits_when_its_look_raises", function(W)
	-- QA FR2-3(c)
	local H = paused_with_a_change(W)
	H.handlers.closing_look = function() local t = nil; return t.boom end
	local r = call(W, H, 5, "quit", {})
	eq(#W.posted, 1, "quit posted"); has(r.result.closing_look.failed, "a nil value")
end)

test("a_ship_departed_check_named_with_eval_skips_the_gate", function(W)
	-- QA FR2-3(d)
	W.registry[#W.registry + 1] = stubs.handle({ Name = "Evaluator 2" })
	local H = boot(W)
	eq(call(W, H, 1, "check", { kind = "departed", value = "Evaluator 2" }).ok, true, "checked")
	eq(W.sexps[#W.sexps], "( has-departed-delay 0 !Evaluator 2! )", "the fixed operator")
end)

test("closing_look_runs_in_gameplay_with_only_one_of_the_hooks", function(W)
	-- QA FR2-3(e): both hooks are needed for the engine's own look
	for _, only in ipairs({ "On State End", "On Mission About To End" }) do
		local on = {}
		long_mission(W, 3, on)
		local H = boot(W, { poll_events = true, hooks = { only } })
		W.state, W.mission_time = "GS_STATE_GAME_PLAY", 11
		frames(H, 1)
		eq(H.handlers.closing_look().looked, true, "looked with only " .. only)
	end
end)

test("an_event_name_too_long_for_the_engine_is_unwatched_not_fatal", function(W)
	-- issue #32 QA SA-1/SL-4: past 8192 bytes the engine's sexp buffer ends the engine.
	W.events = { stubs.handle({ Name = string.rep("a", 8200) }) }
	local texts = {}
	W.sexp_fn = function(text) texts[#texts + 1] = text return false end
	local H = boot(W, { poll_events = true })
	W.mission_time = 11
	frames(H, 1)
	for _, t in ipairs(texts) do truthy(#t < 8000, "no long sexp text sent") end
	eq(#H.read_events(0, 100, { "events_unwatched" }).events, 1, "listed as unwatched")
end)

test("a_new_run_starts_with_no_end_reason", function(W)
	-- QA SL-5/CR-4: reset where the run is noticed, so a death on its first frame keeps its reason.
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mission_time = 20
	frames(H, 2)
	H.termination = "mission_end"
	W.mission_time = 0.05                              -- restart
	H.track_run(false)
	eq(H.termination, nil, "reset with the run")
end)

test("closing_look_compares_the_last_second_before_a_stop", function(W)
	-- issue #32 item 11: stop's SIGTERM runs no engine code, so fsoctl asks for this first.
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11
	frames(H, 1)                                     -- the run's first pass: the baseline
	on.E1 = true                                     -- a change after the last pass
	W.state = "GS_STATE_GAME_PAUSED"                 -- a stop from the pause screen
	local r = call(W, H, 5, "closing_look", {})
	eq(r.result.looked, true, "looked"); eq(r.result.saved, true, "and wrote the log")
	local e = H.read_events(0, 100, { "event" }).events
	eq(#e, 1, "the change is logged"); eq(e[1].closing_look, true, "marked as the stop's look")
	eq(e[1].final_look, nil, "not as the mission's end")
	local all = H.read_events(0, 100).events
	eq(all[#all].k, "closing_look", "the look's own record closes it, after what it found")
	eq(#H.read_events(0, 100, { "closing_look" }).events, 1, "one record a look")
	has(cache(W)["events-0000.txt"], '"k":"closing_look"', "on disk (QA SL-11, FR-4f)")
	-- not latched (QA CR-1/SL-2): a stop that does not follow leaves the run's final look to run
	eq(H.poll_mark.final, false, "the run's last look is still to come")
	on.E2 = true
	eq(call(W, H, 6, "closing_look", {}).result.looked, true, "a second look runs")
	eq(#H.read_events(0, 100, { "event" }).events, 2, "and logs only the new change")
end)

test("closing_look_leaves_an_unpaused_stop_to_the_engine", function(W)
	-- QA CR-1: from gameplay the stop's quit closes the mission, and On State End's look is
	-- the better one (after the last simulated frame).
	local on = {}
	long_mission(W, 3, on)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	W.mission_time = 11
	frames(H, 1)
	on.E1 = true
	local r = call(W, H, 5, "closing_look", {})
	eq(r.result.looked, false, "not looked"); has(r.result.why, "engine's own final look")
	eq(#H.read_events(0, 100, { "event" }).events, 0, "nothing logged ahead of it")
end)

test("a_lost_events_chunk_keeps_the_file_numbers_without_a_gap", function(W)
	local H = boot(W)
	H.EVFILE_CHUNK = 2
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if name == "events-0000.txt.tmp" then return nil end
		return real_open(name, mode, path)
	end
	for n = 1, 4 do H.log_event("message", { text = "m" .. n }) H.flush_evfile() end
	eq(H.evfile.chunk, 0, "the lost records were dropped, the chunk number kept (FR2-4)")
	cf.openFile = real_open
	H.log_event("message", { text = "after" })
	H.flush_evfile()
	truthy(cache(W)["events-0000.txt"], "file 0 exists, so readers reach the files after it")
	eq(H.evfile.written, H.evfile.base + #H.evfile.lines, "written counts only what is on disk")
end)

test("a_trace_write_that_keeps_failing_is_dropped_without_a_gap", function(W)
	local H = boot(W)
	H.TRACE_CHUNK = 2
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if string.match(name, "^trace%-") then return nil end
		return real_open(name, mode, path)
	end
	for k = 10, 14 do W.mission_time = k frames(H, 1) end
	eq(H.trace.chunk, 0, "a chunk never on disk is not left behind")
	truthy(H.evlog.counts.trace_write_failed, "the loss is logged")
	truthy(#H.trace.lines <= 3, "and the lines do not pile up (FR1-6, FR2-6)")
	cf.openFile = real_open
	W.mission_time = 15
	frames(H, 1)
	truthy(cache(W)["trace-0000.txt"], "the next write lands in file 0")
end)

test("an_advance_until_damage_counts_from_when_the_bridge_takes_it", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local function hit()
		fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 1,
		                            ShieldDamage = 0 })
	end
	hit(); hit()
	send(W, 1, "advance", { ["until"] = { kind = "damage", value = {} }, pause_after = false })
	frames(H, 2)
	eq(reply(W, 1), nil, "earlier hits do not stop it (FR2-6)")
	hit()
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "condition", "the next hit does")
end)

test("a_busy_advance_still_reports_the_open_second", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	send(W, 1, "advance", { seconds = 60, pause_after = false })
	frames(H, 1)
	for n = 1, 40 do H.log_event("message", { text = "m" .. n }) end
	fire(W, "On Ship Damage", { Target = W.player, SourceKind = "COLLISION", HullDamage = 1,
	                            ShieldDamage = 0 })
	call(W, H, 2, "advance_cancel", { seq = 1 })
	frames(H, 1)
	local r = reply(W, 1).result
	truthy(r.events_truncated, "more than the digest holds")
	eq(#r.open_damage, 1, "the open second is still reported (FR2-5)")
	-- the cursor goes on after the 30 shown: reading from it gives the rest, none skipped
	eq(#r.events, 30, "the digest's size"); eq(r.cursor, r.events[30].i + 1, "cursor after the last shown")
	local rest = H.read_events(r.cursor, 100, { "message" }).events
	eq(#rest, 10, "the ten messages the digest left out"); eq(rest[1].text, "m31", "none skipped")
	eq(r.events_dropped, false, "nothing was pushed out of the ring")
end)

-- ---- QA round 6 (fix-round seat FR3) ------------------------------------------------------------
test("a_full_disk_never_replaces_a_good_file", function(W)
	local H = boot(W)
	truthy(H.write_atomic("probe.txt", "good\n"), "a normal write succeeds")
	-- each check on its own (FR4-3): nothing fits, the flush fails, the disk fills partway
	for _, mode in ipairs({ "disk_full", "flush_fail", "disk_short" }) do
		W[mode] = true
		eq(H.write_atomic("probe.txt", "a longer new text\n"), false, mode .. ": the write fails")
		eq(cache(W)["probe.txt"], "good\n", mode .. ": the good file stays")
		eq(cache(W)["probe.txt.tmp"], nil, mode .. ": no temp file left behind")
		W[mode] = nil
	end
end)

test("a_failure_in_mid_chunk_keeps_what_the_chunk_already_saved", function(W)
	local H = boot(W)
	H.EVFILE_CHUNK = 3
	H.log_event("message", { text = "saved-1" })
	H.flush_evfile()
	W.disk_full = true
	for n = 1, 6 do H.log_event("message", { text = "lost-" .. n }) H.flush_evfile() end
	W.disk_full = nil
	truthy(H.evlog.counts.events_write_failed, "the loss happened and was logged")
	truthy(#H.evfile.lines < 2 * H.EVFILE_CHUNK, "the copy stayed bounded")
	H.flush_evfile()
	has(cache(W)["events-0000.txt"], "saved-1", "the record saved before the failure survives (FR3-1)")
	local on_disk = 0
	for name, text in pairs(cache(W)) do
		if string.match(name, "^events%-%d+%.txt$") then
			for _ in string.gmatch(text, "[^\n]+") do on_disk = on_disk + 1 end
		end
	end
	eq(H.evfile.written, on_disk, "events_on_disk counts what is on disk (FR3-6)")
end)

test("a_trace_loss_keeps_the_saved_checkpoints_and_counts_true", function(W)
	local H = boot(W)
	H.TRACE_CHUNK = 3
	W.mission_time = 10
	frames(H, 1)
	eq(H.trace.saved_n, 1, "one checkpoint on disk")
	W.disk_full = true
	for k = 11, 16 do W.mission_time = k frames(H, 1) end
	W.disk_full = nil
	truthy(H.evlog.counts.trace_write_failed, "the loss happened and was logged")
	eq(json.decode(H.trace.lines[1]).k, 10, "the saved checkpoint is kept (FR3-1)")
	W.mission_time = 17
	frames(H, 1)
	local on_disk = 0
	for _ in string.gmatch(cache(W)["trace-0000.txt"], "[^\n]+") do on_disk = on_disk + 1 end
	has(cache(W)["trace-0000.txt"], '"k":10', "and still in the file after recovery")
	eq(call(W, H, 1, "trace_status").result.checkpoints, on_disk, "checkpoints = lines on disk (FR3-6)")
end)

test("a_dialog_hold_released_by_its_time_is_logged", function(W)
	local H = boot(W)
	W.mission_time = 5.2
	send_held(W, 1, "sync", { dialog = true, t = 5, epoch = 0 })
	frames(H, 1)
	truthy(reply(W, 1), "released by its time")
	eq(H.evlog.counts.hold_released_by_time, 1, "and logged, since its popup may be late (FR3-3)")
	local rec = H.read_events(0, 100, { "hold_released_by_time" }).events[1]
	eq(rec.seq, 1, "naming the command (FR4-2)"); eq(rec.hold_t, 5, "and its recorded time")
end)

test("an_advance_with_no_open_damage_reports_null", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 60, pause_after = false })
	frames(H, 1)
	call(W, H, 2, "advance_cancel", { seq = 1 })
	frames(H, 1)
	eq(reply(W, 1).result.open_damage, nil, "null, the shape the events reply uses (FR3-7)")
end)

-- ---- QA round 9 (whole-PR seat WP) --------------------------------------------------------------
test("a_cancelled_advance_pauses_the_game_like_any_stop", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 60 })
	frames(H, 1)
	call(W, H, 2, "advance_cancel", { seq = 1 })
	eq(W.posted[#W.posted], "GS_EVENT_PAUSE_GAME", "the slow caller finds the game paused (WP-2)")
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "cancelled", "and the advance says why")
end)

test("frame_holds_count_frames_within_the_current_run", function(W)
	local H = boot(W)
	frames(H, 50)                                  -- the first run's frames
	W.mission_time = 1                             -- a restart: a new run
	frames(H, 1)
	eq(H.run_frames(), 0, "frames restart with the run (its first frame is 0)")
	send_held(W, 1, "sync", { run_frame = 5, epoch = 1 })
	frames(H, 2)
	eq(reply(W, 1), nil, "this run's frame 5 is not reached at session frame 53 (WP-6)")
	frames(H, 3)
	truthy(reply(W, 1), "it is at this run's frame 5")
	eq(reply(W, 1).at.run_frame, 5, "and the claim stamps the run's frame")
end)

test("a_dialog_hold_under_frame_alignment_releases_at_its_frame", function(W)
	local H = boot(W)
	send_held(W, 1, "sync", { dialog = true, run_frame = 3, epoch = 0 })
	frames(H, 2)
	eq(reply(W, 1), nil, "before its frame it waits for a popup")
	frames(H, 2)
	truthy(reply(W, 1), "after its frame a stale dialog flag cannot stall it (WP-7)")
end)

test("an_expired_hold_that_cannot_be_taken_is_not_called_dropped", function(W)
	local H = boot(W)
	wall_clock(W)
	send_held(W, 1, "sync", { t = 999, deadline_sec = 5 })
	frames(H, 1)
	W.clock = 106
	local real_rename = cf.renameFile
	cf.renameFile = function() return false end      -- the file is busy (WP-10)
	frames(H, 1)
	eq(reply(W, 1), nil, "no 'nothing ran' reply for a command that could still run")
	truthy(cache(W)["cmd-000001.json"], "the command is still there")
	cf.renameFile = real_rename
	frames(H, 1)
	has(reply(W, 1).error, "expired", "once it can be taken, it is dropped with a reply")
	time = nil
end)

test("records_logged_off_gameplay_reach_the_disk_copy", function(W)
	local H = boot(W)
	wall_clock(W)
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	H.log_event("message", { text = "while paused" })
	W.clock = 102
	frames(H, 1)
	has(cache(W)["events-0000.txt"] or "", "while paused", "flushed within about a second (WP-13)")
	time = nil
end)

test("damage_rows_with_equal_totals_sort_the_same_every_run", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	for _, kind in ipairs({ "SHOCKWAVE", "COLLISION", "ASTEROID" }) do
		fire(W, "On Ship Damage", { Target = W.player, SourceKind = kind, HullDamage = 1,
		                            ShieldDamage = 0 })
	end
	local rows = call(W, H, 1, "damage", {}).result.rows
	eq(#rows, 3, "three rows with equal totals and no attacker")
	-- a full key (no table address in it, nothing left to tie) puts them in one order (WP-15)
	eq(rows[1].source .. rows[2].source .. rows[3].source, "ASTEROIDCOLLISIONSHOCKWAVE", "by name")
end)

-- ---- QA round 10 (fix-round seat FR6) -----------------------------------------------------------
test("the_copys_last_record_is_retried_until_it_lands", function(W)
	local H = boot(W)
	H.EVFILE_CHUNK, H.EVFILE_MAX_CHUNKS = 2, 2
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)           -- the disk fills just as the copy caps
		if name == "events-0001.txt.tmp" then return nil end
		return real_open(name, mode, path)
	end
	for n = 1, 3 do H.log_event("message", { text = "m" .. n }) end
	eq(H.evfile.full, true, "the copy stops at the cap")
	truthy(H.evfile.final_pending, "its marker is still to be written (FR6-4)")
	cf.openFile = real_open
	H.flush_evfile()
	has(cache(W)["events-0001.txt"] or "", "events_on_disk_full", "then it lands")
	eq(H.evfile.final_pending, false, "and is not retried again")
end)

test("a_cancel_while_pausing_keeps_the_real_stop_reason", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 0.001 })
	frames(H, 1)
	W.mission_time = 11
	frames(H, 1)                                    -- time is up: pausing
	call(W, H, 2, "advance_cancel", { seq = 1 })
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "time", "the reply keeps why it stopped (FR6-6)")
end)

test("the_off_gameplay_flush_runs_at_most_once_a_second", function(W)
	local H = boot(W)
	wall_clock(W)
	W.state = "GS_STATE_GAME_PAUSED"
	frames(H, 1)
	H.log_event("message", { text = "one" })
	W.clock = 101.5
	frames(H, 1)
	has(cache(W)["events-0000.txt"] or "", "one", "flushed")
	H.log_event("message", { text = "two" })
	W.clock = 101.9
	frames(H, 3)
	eq(string.find(cache(W)["events-0000.txt"], "two", 1, true), nil,
	   "not again within the same second (FR6-8)")
	W.clock = 102.6
	frames(H, 1)
	has(cache(W)["events-0000.txt"], "two", "then on the next second")
	time = nil
end)

-- ---- QA round 11 (fix-round seat FR7) -----------------------------------------------------------
test("the_last_record_is_retried_off_gameplay_too", function(W)
	local H = boot(W)
	wall_clock(W)
	H.EVFILE_CHUNK, H.EVFILE_MAX_CHUNKS = 2, 2
	local real_open = cf.openFile
	cf.openFile = function(name, mode, path)
		if name == "events-0001.txt.tmp" then return nil end
		return real_open(name, mode, path)
	end
	for n = 1, 3 do H.log_event("message", { text = "m" .. n }) end
	truthy(H.evfile.final_pending, "the marker did not land")
	cf.openFile = real_open
	W.state = "GS_STATE_GAME_PAUSED"
	W.clock = 102
	frames(H, 1)
	has(cache(W)["events-0001.txt"] or "", "events_on_disk_full", "the paused-frame flush retries it (FR7-7)")
	time = nil
end)

-- ---- QA round 12 (fix-round seat FR8) -----------------------------------------------------------
test("an_interrupt_whose_hook_is_not_installed_is_refused_by_the_bridge", function(W)
	local H = boot(W, { hooks = { "On Ship Damage" } })     -- On Ship Death Started not installed
	local r = call(W, H, 1, "advance", { seconds = 5, interrupts = { "death" } })
	truthy(not r.ok, "refused, whatever sent it (FR8-4)"); has(r.error, "On Ship Death Started", "names it")
	eq(r.kind, "refused", "a refusal, not a script error: fsoctl maps the kind to its exit code")
	eq(H.advancing, nil, "nothing started")
	send(W, 2, "advance", { seconds = 5, interrupts = { "player_hit" } })
	frames(H, 1)
	truthy(H.advancing, "an interrupt whose hook is installed is accepted")
end)

test("a_damage_condition_without_the_damage_hook_is_refused_by_the_bridge", function(W)
	local H = boot(W, { hooks = { "On Ship Arrive" } })
	local r = call(W, H, 1, "advance", { seconds = 30, ["until"] = { kind = "damage", value = {} } })
	truthy(not r.ok, "refused, whatever sent it (FR9-3)"); has(r.error, "On Ship Damage", "names it")
	local w = call(W, H, 2, "wait", { kind = "damage", value = {} })
	truthy(not w.ok, "the bridge wait too"); has(w.error, "On Ship Damage", "and says why (FR10-7)")
	eq(r.kind, "refused", "advance: a refusal"); eq(w.kind, "refused", "wait: a refusal")
	-- `check` is what a polling wait falls back to: it answered "not met" for ever (issue #20)
	local c = call(W, H, 3, "check", { kind = "damage", value = { since = 0 } })
	truthy(not c.ok, "check too"); eq(c.kind, "refused", "check: a refusal")
	has(c.error, "On Ship Damage", "with the same reason")
	eq(H.advancing, nil, "and nothing was started for the refused advance")
end)

-- Issue #83. The engine applies ship damage, and so runs On Ship Damage, only in single player and
-- on the machine that runs a multiplayer game (the hook's own description in global_hooks.cpp;
-- ship_do_damage: "multiplayer clients don't do damage"). On a client the hook is installed and
-- never called: a wait for a hit would wait for ever, and an empty ledger would say nothing.
test("the_mission_record_says_what_this_session_could_record", function(W)
	-- hooks_from "reference": the list is the engine's own, so a hook off it is not in the build
	local H = boot(W, { hooks = { "On Ship Arrive" }, hooks_from = "reference" })
	W.mp_status = "MULTIPLAYER_CLIENT"
	frames(H, 1)
	local m = H.read_events(0, 100, { "mission" }).events[1]
	eq(m.mp, "MULTIPLAYER_CLIENT", "the engine's own answer for this machine")
	eq(m.hooks["On Ship Arrive"], "installed", "each hook's status")
	eq(m.hooks["On Ship Damage"], "not in this build", "and why one is missing")
	-- as it goes to disk: an object, read back by name
	local line
	for _, l in ipairs(H.evfile.lines) do
		if json.decode(l).k == "mission" then line = l end
	end
	truthy(line, "the record waits in the disk copy's next chunk")
	eq(json.decode(line).hooks["On Ship Damage"], "not in this build", "hooks survive the encoding")
	eq(m.poll_events, false, "this boot asked for no event polling, and the record says so")
	-- a copy: a later change of the bridge's table must not rewrite what a run recorded
	H.hooks_status["On Ship Arrive"] = "changed later"
	eq(m.hooks["On Ship Arrive"], "installed", "the record keeps what was so when the run began")
	H.hooks_status["On Ship Arrive"] = "installed"
end)

-- The role is the run's: the ledger describes the run flown, so its answer must not change when
-- the mission is over (a client's debriefing read "available" with an empty ledger: every seat).
test("the_ledger_keeps_its_runs_role_after_the_mission", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mp_status = "MULTIPLAYER_CLIENT"
	frames(H, 1)
	eq(call(W, H, 1, "damage", {}).result.available, false, "a client, in the mission")
	W.in_mission, W.state = false, "GS_STATE_DEBRIEF"
	frames(H, 1)
	local d = call(W, H, 2, "damage", {}).result
	eq(d.available, false, "and at its debriefing"); has(d.why, "MULTIPLAYER_CLIENT", "with the run's role")
	-- the next run, as the machine that runs the game
	W.mp_status, W.in_mission, W.state, W.mission_time = "MULTIPLAYER_MASTER", true, "GS_STATE_GAME_PLAY", 0
	fire(W, "On Mission About To End", {})
	frames(H, 1)
	d = call(W, H, 3, "damage", {}).result
	eq(d.available, true, "a new run has its own role"); eq(d.why, nil, "no reason")
	local recs = H.read_events(0, 100, { "mission" }).events
	eq(recs[#recs].mp, "MULTIPLAYER_MASTER", "as its mission record says")
end)

-- A condition can become one that cannot be met while its wait runs: a damage wait taken before
-- the mission, on a session that turns out to be a client. That is the wait's answer, a refusal
-- with its reason (exit 7), not a fault of the bridge (it was exit 8, with the error count raised).
test("a_wait_that_becomes_unmeetable_is_refused_not_an_error", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	W.mp_status, W.in_mission, W.state = "MULTIPLAYER_CLIENT", false, "GS_STATE_MULTI_MISSION_SYNC"
	send(W, 1, "wait", { kind = "damage", value = { since = 0 } })
	frames(H, 2)
	eq(reply(W, 1), nil, "taken: the role is not judged before the mission")
	W.in_mission, W.state = true, "GS_STATE_GAME_PLAY"
	frames(H, 1)
	local r = reply(W, 1)
	truthy(r and not r.ok, "answered on the first frame of the mission")
	eq(r.kind, "refused", "as a refusal"); has(r.error, "MULTIPLAYER_CLIENT", "with the reason")
	truthy(r.hint ~= "see bridge_info last_error", "and its own hint")
	eq(H.errors, 0, "the bridge has no error to count")
	eq(next(H.waits), nil, "nothing left waiting")
	-- a real fault in a running wait's condition is still an error: counted once, answered
	-- as one, nothing left waiting (the wait is taken first, then its check breaks)
	send(W, 2, "wait", { kind = "state", value = "GS_STATE_DEBRIEF" })
	frames(H, 2)
	eq(reply(W, 2), nil, "taken")
	local check = H.handlers.check
	H.handlers.check = function() stubs.real_error("boom") end
	frames(H, 1)
	H.handlers.check = check
	local e = reply(W, 2)
	truthy(e and not e.ok, "answered"); eq(e.kind, "script_error", "as a Lua error")
	has(e.error, "wait stopped by a Lua error", "in the old words"); has(e.error, "boom", "with the fault")
	eq(H.errors, 1, "counted once"); eq(next(H.waits), nil, "nothing left waiting")
end)

-- fsoctl refuses `advance` for a session with a match role; a session without one can still be
-- driven into a multiplayer game through the menus, and the bridge is the one that knows.
test("advance_is_refused_in_a_multiplayer_game_whatever_the_session_record_says", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	frames(H, 1)
	for i, status in ipairs({ "MULTIPLAYER_CLIENT", "MULTIPLAYER_HOST", "MULTIPLAYER_MASTER" }) do
		W.mp_status = status
		local a = call(W, H, i, "advance", { seconds = 5, interrupts = { "player_hit" } })
		truthy(not a.ok, status .. ": refused"); eq(a.kind, "refused", "as a refusal")
		has(a.error, "multiplayer", "with the reason")
		has(a.error, "the engine says " .. status, "and whose answer it is (fsoctl's own refusal has no such clause)")
		eq(H.advancing, nil, "nothing started")
	end
	W.mp_status = "SINGLEPLAYER"
	send(W, 9, "advance", { seconds = 1, pause_after = false })
	frames(H, 1)
	truthy(H.advancing ~= nil, "single player still advances")
end)

-- Events that share a name (the engine's lookup ignores case and answers for the first): the
-- later ones are never read, and the run says which names, as it does for unreadable names.
test("events_sharing_a_name_are_noted_once_a_run", function(W)
	local H = boot(W, { poll_events = true, hooks = ALL_HOOKS })
	local function ev(name) return stubs.handle({ Name = name }) end
	W.events = { ev("Wave"), ev("Other"), ev("wave"), ev("WAVE"), ev("Twin"), ev("Twin") }
	frames(H, 1)
	eq(H.read_events(0, 100, { "mission" }).events[1].poll_events, true, "the run says it polls events")
	local notes = H.read_events(0, 100, { "events_unwatched" }).events
	eq(#notes, 1, "one notice")
	eq(notes[1].count, 3, "three events are behind an earlier one of their name")
	eq(notes[1].name, "Wave", "the first such name, as its first event spells it")
	eq(#notes[1].names, 2, "each shared name once"); eq(notes[1].names[2], "Twin", "in mission order")
	has(notes[1].reason, "shares its name", "and why")
	eq(notes[1].more, nil, "the list is whole")
	W.mission_time = (W.mission_time or 0) + 2
	frames(H, 2)
	eq(#H.read_events(0, 100, { "events_unwatched" }).events, 1, "said once a run")
	-- more shared names than the list holds: the notice says so, so a name off the list is
	-- not taken for a name that is not shared
	H.SHARED_NAMES_MAX = 1
	fire(W, "On Mission About To End", {})
	W.mission_time = 0
	frames(H, 1)
	local again = H.read_events(0, 100, { "events_unwatched" }).events
	eq(#again, 2, "a new run says it again")
	eq(#again[2].names, 1, "as many names as the list holds"); eq(again[2].more, true, "and that there are more")
	eq(again[2].count, 3, "the count is of events, cut or not")
end)

-- The run's last look at goals and events leaves a record of its own, so a reader can tell a
-- mission that ended without one (no On State End hook; an engine that died right after the end).
test("the_final_look_leaves_a_record", function(W)
	local H = boot(W, { hooks = ALL_HOOKS, poll_events = true })
	W.mission_time = 11; frames(H, 1)
	fire(W, "On Mission About To End", {})
	eq(#H.read_events(0, 100, { "final_look" }).events, 0, "not before the look")
	W.in_mission = false
	fire(W, "On State End", {})
	local looks = H.read_events(0, 100, { "final_look" }).events
	eq(#looks, 1, "one record for the look")
	fire(W, "On State End", {})
	eq(#H.read_events(0, 100, { "final_look" }).events, 1, "and only one a run")
	local ends = H.read_events(0, 100, { "mission_end" }).events
	truthy(looks[1].i > ends[1].i, "after the run's mission_end")
end)

test("damage_is_refused_where_the_engine_does_not_apply_it", function(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local n = 0
	local function ask(cmd, args) n = n + 1 return call(W, H, n, cmd, args) end
	-- each part in its own run: the ledger answers for the run it describes
	local function run_as(status)
		if H.run_mark.mission ~= nil then fire(W, "On Mission About To End", {}) end
		W.mp_status, W.mission_time = status, 0
		frames(H, 1)
	end
	-- MULTIPLAYER_HOST alone: a player who hosts a game that a standalone server runs
	for _, status in ipairs({ "MULTIPLAYER_CLIENT", "MULTIPLAYER_HOST" }) do
		run_as(status)
		local c = ask("check", { kind = "damage", value = { since = 0 } })
		truthy(not c.ok, status .. ": a damage condition is refused"); eq(c.kind, "refused", "as a refusal")
		has(c.error, status, "naming the role")
		has(c.hint, "MULTIPLAYER_MASTER", "and who is told of damage")
		local d = ask("damage", {}).result
		eq(d.available, false, status .. ": the ledger is not fed here"); has(d.why, status, "and says why")
	end
	for _, status in ipairs({ "SINGLEPLAYER", "MULTIPLAYER_MASTER" }) do
		run_as(status)
		truthy(ask("check", { kind = "damage", value = { since = 0 } }).ok, status .. ": applied here")
		local d = ask("damage", {}).result
		eq(d.available, true, status .. ": fed"); eq(d.why, nil, "no reason to give")
	end
	-- outside a mission the role is not settled: a host is a client until it creates its game
	W.mp_status, W.in_mission = "MULTIPLAYER_CLIENT", false
	truthy(ask("check", { kind = "damage", value = { since = 0 } }).ok, "not judged before the mission")
end)

test("a_missing_damage_hook_gives_its_own_reason", function(W)
	local H = boot(W, { hooks = { "On Ship Arrive" }, hooks_from = "reference" })
	W.mp_status = "MULTIPLAYER_CLIENT"        -- the hook comes first: it is what a newer build fixes
	frames(H, 1)
	local c = call(W, H, 5, "check", { kind = "damage", value = { since = 0 } })
	truthy(not c.ok, "the condition is refused"); has(c.error, "On Ship Damage", "for the hook")
	truthy(not string.find(c.error, "MULTIPLAYER_CLIENT", 1, true), "not for the role")
	local d = call(W, H, 6, "damage", {}).result
	eq(d.available, false, "no hook"); has(d.why, "On Ship Damage", "the hook is named")
	has(d.why, "not in this build", "with its status")
	truthy(not string.find(d.why, "MULTIPLAYER_CLIENT", 1, true), "the hook, not the role")
end)

-- H.INTERRUPT_HOOKS is the only copy of which hook feeds which interrupt. Each row is checked by
-- name: a dropped row would accept an interrupt that can never fire, a misspelled hook would
-- refuse it for good.
test("every_hook_fed_interrupt_names_its_hook_when_refused", function(W)
	local H = boot(W, { hooks = { "On Mission About To End" } })      -- none of the feeding hooks
	local rows = { { "player_hit", "On Ship Damage" }, { "death", "On Ship Death Started" },
	               { "arrive", "On Ship Arrive" }, { "depart", "On Ship Depart" },
	               { "message", "On Message Received or On HUD Message Received" } }
	for i, row in ipairs(rows) do
		local r = call(W, H, i, "advance", { seconds = 5, interrupts = { row[1] } })
		truthy(not r.ok, row[1] .. " is refused"); eq(r.kind, "refused", row[1] .. " kind")
		has(r.error, "the " .. row[1] .. " interrupt needs the " .. row[2] .. " hook", row[1])
		eq(H.advancing, nil, "nothing started for " .. row[1])
	end
end)

test("every_hook_fed_interrupt_is_accepted_when_its_hook_is_installed", function(W)
	-- the other direction: a row naming a hook that does not exist would refuse for good
	local H = boot(W, { hooks = ALL_HOOKS })
	send(W, 1, "advance", { seconds = 5,
	                        interrupts = { "player_hit", "death", "arrive", "depart", "message" } })
	frames(H, 1)
	truthy(H.advancing, "all five are accepted with every hook installed")
end)

test("the_message_interrupt_is_accepted_with_either_of_its_two_hooks", function(W)
	local H = boot(W, { hooks = { "On HUD Message Received" } })
	send(W, 1, "advance", { seconds = 5, interrupts = { "message" } })
	frames(H, 1)
	truthy(H.advancing, "the HUD hook alone is enough")
end)

test("the_message_interrupt_is_accepted_with_its_first_hook_alone", function(W)
	local H = boot(W, { hooks = { "On Message Received" } })
	send(W, 1, "advance", { seconds = 5, interrupts = { "message" } })
	frames(H, 1)
	truthy(H.advancing, "the message hook alone is enough")
end)

test("advance_stops_when_the_hull_falls_below_the_floor", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 60, interrupts = { "player_hull_below:40" },
	                        pause_after = false })
	frames(H, 2)
	eq(reply(W, 1), nil, "hull 50%")
	W.player.HitpointsLeft = 30
	frames(H, 1)
	local r = reply(W, 1).result
	eq(r.interrupt.k, "player_hull_below", "kind"); eq(r.interrupt.hull_pct, 30, "hull")
end)

test("advance_stops_on_its_condition_and_on_player_death", function(W)
	local H = boot(W)
	send(W, 1, "advance", { ["until"] = { kind = "mission_time", value = 13 }, pause_after = false })
	frames(H, 1)
	W.mission_time = 13
	frames(H, 1)
	eq(reply(W, 1).result.stopped_because, "condition", "until")
	send(W, 2, "advance", { seconds = 30, pause_after = false })
	frames(H, 1)
	W.player = stubs.ghost()
	frames(H, 1)
	local r = reply(W, 2).result
	eq(r.stopped_because, "player_dead", "dead"); eq(r.player, nil, "no player ship")
end)

test("advance_refuses_what_it_cannot_do", function(W)
	local H = boot(W)
	has(call(W, H, 1, "advance", { seconds = 1, interrupts = { "bogus" } }).error,
	    "unknown interrupt bogus")
	has(call(W, H, 2, "advance", { seconds = 1, interrupts = { "player_hull_below:x" } }).error,
	    "needs a percentage")
	has(call(W, H, 3, "advance", {}).error, "give seconds, until, or both")
	has(call(W, H, 4, "advance", { seconds = 0 }).error, "seconds must be")
	has(call(W, H, 5, "advance", { ["until"] = { kind = "destroyed", value = "Nobody" } }).error,
	    "no ship named Nobody")
	send(W, 6, "advance", { seconds = 10 })
	frames(H, 1)
	has(call(W, H, 7, "advance", { seconds = 1 }).error, "already running")
	W.state = "GS_STATE_MAIN_MENU"
	W.in_mission = false
	has(call(W, H, 8, "sitrep").error, "not in a mission")
end)

test("advance_cancel_ends_the_advance_with_a_reply", function(W)
	local H = boot(W)
	send(W, 1, "advance", { seconds = 30, pause_after = false })
	frames(H, 1)
	eq(call(W, H, 2, "advance_cancel", { seq = 9 }).result.cancelled, false, "wrong seq")
	eq(call(W, H, 3, "advance_cancel", { seq = 1 }).result.cancelled, true, "cancelled")
	eq(reply(W, 1).result.stopped_because, "cancelled", "the advance answers")
	eq(H.advancing, nil, "free for the next")
end)

test("sitrep_lists_threats_incoming_and_the_player", function(W)
	local me = flyer("Alpha 1", 1, { HitpointsLeft = 60, HitpointsMax = 120,
		Shields = { CombinedMax = 200, CombinedLeft = 150 } })
	local near = flyer("Mara 1", 2, { Team = stubs.team("Hostile"), Target = me,
		Position = vec(0, 0, 300) })
	local far = flyer("Mara 2", 3, { Team = stubs.team("Hostile"), Position = vec(0, 0, 9000) })
	local mid = flyer("Mara 3", 4, { Team = stubs.team("Hostile"), Position = vec(-500, 0, 0) })
	local friend = flyer("Alpha 2", 5, { Position = vec(0, 10, 0) })
	rawset(me, "Target", near)
	W.ships = { me, near, far, mid, friend }
	W.player = me
	W.weapons = { shot(near, "Weapon", "Javelin", { HomingObject = me, Position = vec(0, 0, 100),
		Physics = stubs.handle({ Velocity = vec(0, 0, -50) }) }),
		shot(near, "Weapon", "Javelin", { HomingObject = friend, Position = vec(0, 0, 50),
		Physics = stubs.handle({ Velocity = vec(0, 0, -50) }) }),
		shot(near, "Weapon", "Javelin", { HomingObject = me, Position = vec(0, 0, 400),
		Physics = stubs.handle({ Velocity = vec(0, 0, -50) }) }) }
	local H = boot(W, { hooks = ALL_HOOKS })
	fire(W, "On Ship Death Started", { Ship = friend })
	local r = call(W, H, 1, "sitrep").result
	eq(r.cover.mp, "SINGLEPLAYER", "what its recent list rests on")
	eq(type(r.cover.hooks), "table", "and the hooks")
	local p = r.player
	eq(p.hull_pct, 50, "hull"); eq(p.shield_pct, 75, "shields"); eq(p.weapon_energy_pct, 80, "energy")
	eq(p.afterburner_pct, 25, "afterburner"); eq(p.countermeasures, 12, "countermeasures")
	eq(p.speed, 50, "speed"); eq(p.secondary_ammo[1].weapon, "Harpoon", "bank")
	eq(p.target.name, "Mara 1", "target"); eq(p.target.range, 300, "target range")
	eq(p.target.direction.forward, 1, "target ahead")
	eq(#r.threats, 2, "hostiles in range only"); eq(r.threats_in_range, 2, "count")
	eq(r.threats[1].name, "Mara 1", "nearest first"); eq(r.threats[1].targeting_me, true, "on me")
	eq(r.threats[2].targeting_me, false, "not on me")
	eq(#r.incoming, 2, "only weapons homing on me"); eq(r.incoming[1].eta, 2, "nearest first")
	eq(r.incoming_total, 2, "and how many there are")
	local cut = call(W, H, 3, "sitrep", { limit = 1 }).result
	eq(#cut.incoming, 1, "a limit cuts the list"); eq(cut.incoming_total, 2, "and the total says so")
	eq(r.goals[1].status, "incomplete", "goals")
	eq(r.recent[#r.recent].ship, "Alpha 2", "recent deaths")
	eq(#call(W, H, 2, "sitrep", { radius = 400 }).result.threats, 1, "radius")
end)

-- Issue #96: the threats to a ship that is not the player's. The player is at 0 looking along +z, the
-- escort at z = 1000 looking the other way, and its threats are on both sides of it, so that near to
-- one is not near to the other and ahead of one is behind the other.
local function escort_world(W)
	-- a ship whose # and [i] give its subsystems: guns[i] = { target or false, hull, locked }
	local function armed(name, sig, extra, guns, axes)
		local s = flyer(name, sig, extra, axes)
		for i, g in ipairs(guns or {}) do
			s[i] = stubs.handle({ Target = g[1] or stubs.ship("-").Target, HitpointsLeft = g[2] or 50,
			                      TurretLocked = g[3] == true })
		end
		return s
	end
	local hostile = { Team = stubs.team("Hostile") }
	local function at(z, extra)
		local t = { Position = vec(0, 0, z) }
		for k, v in pairs(extra or {}) do t[k] = v end
		return t
	end
	local E = { me = armed("Alpha 1", 1) }
	E.iota = armed("Iota 1", 2, at(1000, { HitpointsLeft = 30, HitpointsMax = 120,
		Shields = { CombinedMax = 200, CombinedLeft = 50 } }), { { false } },
		{ vec(-1, 0, 0), vec(0, 1, 0), vec(0, 0, -1) })
	E.turncoat = armed("Beta 1", 3, at(-1500, { Team = stubs.team("Neutral"), Target = E.iota,
		isDying = function() return true end }))
	E.cruiser = armed("Mara", 4, at(3000, { Team = hostile.Team, Target = E.me }),
		{ { E.iota }, { false }, { E.me }, { E.iota }, { E.iota, 0 }, { E.iota, 50, true } })
	E.disarmed = armed("Mara 2", 5, at(900, hostile), { { E.iota, 0 }, { E.iota, 50, true } })
	rawset(E.me, "Target", E.iota)           -- the player's own target does not make it a threat
	W.ships = { E.me, E.iota, E.turncoat, E.cruiser, E.disarmed }
	W.registry = { E.me, E.iota, E.turncoat, E.cruiser, E.disarmed, stubs.ship("Late 1") }
	W.player = E.me
	local function bomb(target, z, by) return shot(by, "Weapon", "Cyclops", { HomingObject = target,
		Position = vec(0, 0, z), Physics = stubs.handle({ Velocity = vec(0, 0, -50) }) }) end
	W.weapons = { bomb(E.iota, 700, nil), bomb(E.me, 1100, E.cruiser), bomb(E.iota, 1200, E.cruiser) }
	return E
end

test("sitrep_protect_lists_the_threats_to_another_ship", function(W)
	escort_world(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local r = call(W, H, 1, "sitrep", { protect = "iota 1" }).result
	local p = r.protect
	eq(p.name, "Iota 1", "found whatever the case"); eq(p.hull_pct, 25, "hull"); eq(p.shield_pct, 25, "shields")
	eq(p.your_range, 1000, "how far from the player"); eq(p.direction.forward, 1, "and where")
	local near, far = p.incoming[1], p.incoming[2]
	eq(#p.incoming, 2, "only what homes on it"); eq(near.range, 200, "nearest to it first"); eq(far.range, 300, "then")
	eq(near.eta, 4, "to it"); eq(near.weapon, "Cyclops", "what"); eq(near.fired_by, "Mara", "whom to go after")
	eq(near.your_range, 1200, "from the player"); eq(far.your_range, 700, "too")
	eq(far.direction.forward, 1, "ahead of the player")
	eq(near.direction.forward, 1, "ahead of the player, though behind the escort")
	eq(far.fired_by, nil, "its launcher is gone")
	local mara, beta = p.attackers[1], p.attackers[2]
	eq(#p.attackers, 2, "not the ship with dead or locked guns alone, nor the player")
	eq(mara.name, "Mara", "nearest to it first, by guns alone"); eq(mara.range, 2000, "from it")
	eq(mara.your_range, 3000, "from the player"); eq(mara.turrets, 2, "working guns on it")
	eq(mara.direction.forward, 1, "ahead of the player"); eq(mara.dying, false, "whole")
	eq(beta.team, "Neutral", "a turncoat"); eq(beta.turrets, 0, "no guns"); eq(beta.range, 2500, "farther")
	eq(beta.direction.forward, -1, "behind the player"); eq(beta.dying, true, "breaking up")
	eq(beta.hull_pct, 75, "hull"); eq(beta.class, "GTF Ulysses", "class")
	eq(r.incoming[1].fired_by, nil, "the player's own list is as it was"); eq(r.incoming[1].your_range, nil, "too")
	eq(r.incoming[1].range, 1100, "and from the player")
end)

test("sitrep_protect_limits_refusals_and_a_dead_player", function(W)
	local E = escort_world(W)
	local H = boot(W, { hooks = ALL_HOOKS })
	local p = call(W, H, 2, "sitrep", { protect = "Iota 1", limit = 1 }).result.protect
	eq(#p.attackers, 1, "cut"); eq(p.attackers_total, 2, "and says so")
	eq(#p.incoming, 1, "cut"); eq(p.incoming_total, 2, "and says so")
	eq(call(W, H, 3, "sitrep").result.protect, nil, "only when asked")
	has(call(W, H, 4, "sitrep", { protect = "Nobody" }).error, "no ship named Nobody")
	has(call(W, H, 5, "sitrep", { protect = "Late 1" }).error, "Late 1 is not in the mission now")
	W.wings = { stubs.handle({ Name = "Iota" }) }
	has(call(W, H, 6, "sitrep", { protect = "Iota" }).error, "Iota is not in the mission now")
	W.ships, W.player = { E.iota, E.turncoat, E.cruiser }, stubs.ghost()
	-- the player is dead: no directions, the rest stands
	send(W, 7, "sitrep", { protect = "Iota 1" })
	frames(H, 1)
	p = reply(W, 7).result.protect
	eq(#p.attackers, 2, "still there"); eq(p.attackers[1].your_range, nil, "from nobody")
	eq(p.incoming[1].direction, nil, "no direction"); eq(p.incoming[1].range, 200, "still from it")
end)

test("summary_has_the_sim_result_shape", function(W)
	local H = boot(W, { seed = 99 })
	frames(H, 2)
	local r = call(W, H, 1, "summary").result
	eq(r.schema, 1, "schema"); eq(r.seed, 99, "seed"); eq(r.termination, "running", "running")
	eq(r.goals[1].type, "primary", "goal type"); eq(r.goals[1].status, "incomplete", "goal status")
	eq(r.simulated_seconds, 10, "mission time"); eq(r.gameplay_frames, 3, "frames")
	eq(r.trace_checkpoints, 1, "trace")
	W.in_mission = false
	W.state = "GS_STATE_MAIN_MENU"
	local out = call(W, H, 2, "summary").result
	eq(out.termination, "not_in_mission", "outside a mission")
end)

test("summary_says_when_a_players_death_would_not_show", function(W)
	-- issue #105: without the death hook a run the player died in reads "running"
	local H = boot(W, { hooks = ALL_HOOKS })
	frames(H, 2)
	eq(call(W, H, 1, "summary").result.termination_note, nil, "the hook is there")
	local some = {}
	for _, h in ipairs(ALL_HOOKS) do
		if h ~= "On Ship Death Started" then some[#some + 1] = h end
	end
	H = boot(W, { hooks = some })
	frames(H, 2)
	local r = call(W, H, 2, "summary").result
	eq(r.termination, "running", "as far as it can tell")
	has(r.termination_note, "On Ship Death Started hook is not installed (not found", "and why")
	W.hv = {}; W.hooks_added["On Mission About To End"]()
	W.state = "GS_STATE_DEBRIEF"                    -- no gameplay frame follows, which would be a new run
	r = call(W, H, 3, "summary").result
	eq(r.termination, "mission_end", "the end"); has(r.termination_note, "Death Started", "still said")
	H = boot(W, { hooks = {} })
	W.state = "GS_STATE_MAIN_MENU"; W.in_mission = false
	frames(H, 1)
	eq(call(W, H, 4, "summary").result.termination_note, nil, "no run yet: nothing missed")
	W.state = "GS_STATE_GAME_PLAY"; W.in_mission = true; frames(H, 2)
	W.state = "GS_STATE_MAIN_MENU"; W.in_mission = false; frames(H, 1)
	r = call(W, H, 5, "summary").result
	eq(r.termination, "not_in_mission", "a build with no hooks"); has(r.termination_note, "Death", "said")
	has(r.termination_note, "; the mission's end would not show here: the On Mission About To End "
		.. "hook is not installed", "both")
	some = {}
	for _, h in ipairs(ALL_HOOKS) do
		if h ~= "On Mission About To End" then some[#some + 1] = h end
	end
	W.state = "GS_STATE_GAME_PLAY"; W.in_mission = true
	H = boot(W, { hooks = some })
	frames(H, 2)
	r = call(W, H, 6, "summary").result
	has(r.termination_note, "the mission's end would not show here", "only the end is missing")
	eq(string.find(r.termination_note, "death", 1, true), nil, "and nothing about the death")
end)

test("events_carry_what_the_log_rests_on", function(W)
	W.mp_status = "MULTIPLAYER_CLIENT"
	local H = boot(W, { multi_role = "client", hooks = ALL_HOOKS })
	frames(H, 2)
	local c = call(W, H, 1, "events", {}).result.cover
	eq(c.mp, "MULTIPLAYER_CLIENT", "its part"); eq(c.hooks["On Ship Damage"], "installed", "its hooks")
	eq(c.poll_events, false, "and whether it compares event states")
end)

test("heartbeat_counts_gameplay_frames", function(W)
	local H = boot(W)
	H.HEARTBEAT_EVERY = 1
	frames(H, 3)
	frames(H, 2, true)
	eq(heartbeat(W).gameplay_frames, 3, "popup frames are not gameplay frames")
end)


-- ---- issue #68: campaign play ----------------------------------------------------------------
-- A --campaign session loads the campaign at the main hall and starts it once; each handoff
-- leaves one "campaign" event record, and the pools are read only on a briefing frame.

local function campaign_boot(W, extra)
	local sw = { campaign = "FreeSpace2", pilot_mode = "create" }
	for k, v in pairs(extra or {}) do sw[k] = v end
	W.state, W.in_mission = "GS_STATE_MAIN_MENU", false
	return boot(W, sw)
end

local function campaign_records(H)
	return H.read_events(0, 100, { "campaign" }).events
end

local function count(list, value)
	local n = 0
	for _, v in ipairs(list) do if v == value then n = n + 1 end end
	return n
end

test("campaign_is_loaded_and_started_once_at_the_main_hall", function(W)
	local H = campaign_boot(W)
	eq(H.switch_status.campaign, "pending", "pending before the main hall")
	frames(H, 3)
	eq(#W.loaded_campaigns, 1, "loaded once")
	eq(W.loaded_campaigns[1], "FreeSpace2", "name")
	eq(count(W.posted, "GS_EVENT_NEW_CAMPAIGN"), 1, "the ready room's event, once")
	eq(H.switch_status.campaign, "starting", "starting until a mission screen is reached")
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	eq(H.switch_status.campaign, "done", "done at the mission's first screen")
end)

test("campaign_is_not_started_again_on_a_return_to_the_main_hall", function(W)
	local H = campaign_boot(W)
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 2)
	eq(#W.loaded_campaigns, 1, "loaded once")
	eq(count(W.posted, "GS_EVENT_NEW_CAMPAIGN"), 1, "posted once")
end)

test("campaign_start_that_falls_back_to_the_main_hall_is_not_done", function(W)
	-- QA XFA-9: a passing state (START_GAME) then a popup and the main hall again is no start;
	-- the load screen's frames do not count toward the window (QA FR-2).
	local H = campaign_boot(W)
	H.CAMPAIGN_START_FRAMES = 4
	frames(H, 1)
	W.state = "GS_STATE_START_GAME"
	frames(H, 20)
	eq(H.switch_status.campaign, "starting", "a long load uses none of the window")
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 6)
	has(H.switch_status.campaign, "failed: FreeSpace2 did not start in 4 frames")
	has(H.switch_status.campaign, "the campaign is over or has no missions")
end)

test("campaign_start_parked_off_the_main_hall_ends_failed", function(W)
	-- QA WP-8: every loop has a bound; a start that leaves the main hall for something else.
	local H = campaign_boot(W)
	H.CAMPAIGN_START_FRAMES = 2
	frames(H, 1)
	W.state = "GS_STATE_TECH_MENU"
	frames(H, 90)
	eq(H.switch_status.campaign, "starting", "below the backstop")
	frames(H, 20)
	has(H.switch_status.campaign, "reached no mission screen")
end)

test("a_long_load_or_cutscene_does_not_trip_the_start_backstop", function(W)
	-- QA FR4-3: GS_STATE_START_GAME frames (a briefing cutscene runs them fast) and popup frames
	-- do not count toward the backstop.
	local H = campaign_boot(W)
	H.CAMPAIGN_START_FRAMES = 2
	frames(H, 1)
	W.state = "GS_STATE_START_GAME"
	frames(H, 150)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	eq(H.switch_status.campaign, "done", "started")
end)

test("main_hall_popup_frames_leave_the_main_hall_s_own_answer", function(W)
	local H = campaign_boot(W)
	H.CAMPAIGN_START_FRAMES = 2
	frames(H, 150, true)                           -- a popup over the main hall
	frames(H, 3)
	has(H.switch_status.campaign, "did not start in")
end)

test("end_game_is_refused_where_the_engine_would_end", function(W)
	-- QA FR4-2: the pause screen is where advance leaves a mission
	local H = boot(W, {})
	W.files["data/cache"]["allow_eval"] = ""
	H.allow_eval = true
	W.state = "GS_STATE_GAME_PAUSED"
	local r = call(W, H, 1, "post_event", { name = "GS_EVENT_END_GAME" })
	eq(r.ok, false, "refused"); has(r.error, "would end the engine"); eq(#W.posted, 0, "not posted")
	W.state = "GS_STATE_DEBRIEF"
	eq(call(W, H, 2, "post_event", { name = "GS_EVENT_END_GAME" }).ok, true, "from the debriefing")
end)

test("events_that_end_the_engine_are_refused_however_they_are_named", function(W)
	-- QA FR5-1/FR5-2: the guard reads the resolved event, and refuses the unhandled two
	local H = boot(W, {})
	H.allow_eval = true
	W.state = "GS_STATE_GAME_PAUSED"
	local low = call(W, H, 1, "post_event", { name = "gs_event_end_game" })
	eq(low.ok, false, "lowercase name"); has(low.error, "would end the engine")   -- QA FR6-2
	eq(call(W, H, 3, "post_event", { name = "GS_EVENT_TOGGLE_FULLSCREEN" }).ok, false,
	   "fullscreen toggle (QA FR6-3)")
	W.state = "GS_STATE_GAME_PLAY"
	local r = call(W, H, 2, "post_event", { name = "GS_EVENT_TOGGLE_GLIDE" })
	eq(r.ok, false, "glide"); has(r.error, "from every state")
	eq(#W.posted, 0, "nothing posted")
end)

test("raw_events_are_refused_at_scpui_s_debriefing", function(W)
	-- QA FR6-1: SCPUI's override skips debrief_close; its own replay goes through ui.Debriefing
	local H = boot(W, {})
	H.allow_eval = true
	W.state = "GS_STATE_DEBRIEF"
	eq(call(W, H, 1, "post_event", { name = "GS_EVENT_START_GAME" }).ok, true, "stock: allowed")
	rawset(_G, "ScpuiSystem", {})
	local r = call(W, H, 2, "post_event", { name = "GS_EVENT_START_GAME" })
	eq(r.ok, false, "SCPUI: refused"); has(r.hint, "replayMission")
	eq(call(W, H, 3, "post_event", { name = "GS_EVENT_END_GAME" }).ok, false, "END_GAME too")
	eq(#W.posted, 1, "only the stock one posted")
end)

test("a_start_parked_under_a_popup_off_the_main_hall_stays_starting", function(W)
	-- QA FR5-4: dialog frames count nowhere, wherever they are
	local H = campaign_boot(W)
	H.CAMPAIGN_START_FRAMES = 2
	frames(H, 1)
	W.state = "GS_STATE_TECH_MENU"
	frames(H, 150, true)
	eq(H.switch_status.campaign, "starting", "the popup waits for an answer")
end)

test("a_simulator_briefing_reads_no_pools", function(W)
	-- QA WP-6: the campaign check comes before the pool read: no read for a record that will not
	-- be written (QA FR4-6: the stand-in's pools are off, so a read shows as fatal here; in a real
	-- simulator briefing they are live).
	local H = campaign_boot(W)
	frames(H, 1)
	W.in_campaign = false
	W.state, W.pools_live = "GS_STATE_BRIEFING", false
	frames(H, 3)
	eq(#campaign_records(H), 0, "none")
end)

test("campaign_resumed_at_a_loop_offer_is_started", function(W)
	-- QA FR-1: a pilot whose last mission offered a loop starts at the loop offer.
	local H = campaign_boot(W)
	frames(H, 1)
	W.state = "GS_STATE_LOOP_BRIEF"
	frames(H, 1)
	eq(H.switch_status.campaign, "done", "done")
	eq(H.errors, 0, "no error")
end)

test("campaign_start_window_does_not_count_popup_frames", function(W)
	-- QA CR-5/SL-3/TA-7: a popup waiting for an answer must not use up the window.
	local H = campaign_boot(W)
	H.CAMPAIGN_START_FRAMES = 4
	frames(H, 1)
	frames(H, 10, true)
	eq(H.switch_status.campaign, "starting", "still waiting behind the popup")
	frames(H, 4)
	has(H.switch_status.campaign, "failed:")
end)

test("campaign_without_a_valid_player_is_reported", function(W)
	W.no_player = true
	local H = campaign_boot(W)
	frames(H, 1)
	has(H.switch_status.campaign, "failed: no valid player")
	eq(#W.loaded_campaigns, 0, "nothing loaded")
	eq(H.errors, 1, "counted as a bridge error")
end)

test("campaign_start_refused_by_the_engine_is_reported", function(W)
	ba.postGameEvent = function() return false end
	local H = campaign_boot(W)
	frames(H, 1)
	has(H.switch_status.campaign, "failed: postGameEvent GS_EVENT_NEW_CAMPAIGN")
end)

test("no_campaign_switch_means_no_load_and_no_records", function(W)
	W.state, W.in_mission = "GS_STATE_MAIN_MENU", false
	local H = boot(W, { pilot_mode = "create" })
	frames(H, 2)
	W.state, W.pools_live = "GS_STATE_BRIEFING", true
	frames(H, 3)
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 2)
	eq(#W.loaded_campaigns, 0, "nothing loaded")
	eq(#campaign_records(H), 0, "no records")
	eq(H.switch_status.campaign, nil, "no status")
end)

test("briefing_record_carries_pools_and_unlocks_read_on_its_second_frame", function(W)
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.pools_live, W.mission_file = "GS_STATE_BRIEFING", true, "SM1-02"
	W.prev_mission, W.next_mission = "SM1-01.fs2", "SM1-02.fs2"
	frames(H, 1)
	eq(#campaign_records(H), 0, "not on the first frame")
	frames(H, 3)
	local r = campaign_records(H)
	eq(#r, 1, "one record per briefing")
	eq(r[1].screen, "briefing", "screen")
	eq(r[1].campaign, "FreeSpace2", "campaign")
	eq(r[1].mission, "SM1-02", "mission")
	eq(r[1].previous, "SM1-01", "previous, without .fs2")
	eq(r[1].next, nil, "no next before the debriefing")
	eq(r[1].ships["GTF Ulysses"], 2, "ship pool")
	eq(r[1].ships["GTF Myrmidon"], nil, "a class not offered (-1) is left out")
	eq(r[1].weapons["Rockeye"], 15, "weapon pool")
	eq(r[1].weapons["Subach HL-7"], nil, "an empty class is left out")
	eq(table.concat(r[1].allowed_ships, ","), "GTF Ulysses", "allowed ships")
	eq(table.concat(r[1].allowed_weapons, ","), "Subach HL-7,Rockeye", "allowed weapons, used up or not")
end)

test("scpui_briefing_pools_are_not_read", function(W)
	-- Under SCPUI the pools are still empty during the briefing (probed on SM1-01, MVPS 5).
	ScpuiSystem = {}
	local H = campaign_boot(W)
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"   -- pools_live unset: a read would be recorded as fatal
	frames(H, 3)
	ScpuiSystem = nil
	local r = campaign_records(H)
	eq(#r, 1, "record")
	eq(r[1].ships, json.null, "ships left out (json null)")
	has(r[1].pools_note, "SCPUI", "note")
	eq(#r[1].allowed_ships, 1, "allowed still read")
end)

test("empty_pools_are_objects_in_the_record", function(W)
	-- QA TA-8: a fully used pool must encode as {} for a reader that calls .get on it.
	for i = 1, 2 do W.ship_pool[i], W.weapon_pool[i] = -1, 0 end
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.pools_live = "GS_STATE_BRIEFING", true
	frames(H, 3)
	local text = table.concat(H.evfile.lines, "\n")
	has(text, '"ships":{}', "ships")
	has(text, '"weapons":{}', "weapons")
end)

test("briefing_pool_read_comes_before_the_skip_commits", function(W)
	-- QA SL-7: the order is a relation between two constants, pinned here.
	local H = campaign_boot(W, { skip_briefing = true })
	truthy(H.CAMPAIGN_POOL_FRAME < H.BRIEFING_COMMIT_FRAME, "pool frame before commit frame")
	frames(H, 1)
	W.state, W.pools_live = "GS_STATE_BRIEFING", true
	local at_commit
	ui.Briefing.commitToMission = function()
		at_commit = #campaign_records(H)
		W.pools_live = false   -- the briefing closes on commit, and the pools with it
		return COMMIT_SUCCESS
	end
	frames(H, 8)
	eq(at_commit, 1, "the record was taken before commit")
end)

test("briefing_record_skips_frames_a_popup_covers", function(W)
	-- QA TA-1: the popup comes after the briefing's first frame, so the timer is running.
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.pools_live = "GS_STATE_BRIEFING", true
	frames(H, 1)
	frames(H, 3, true)
	eq(#campaign_records(H), 0, "nothing read on popup frames")
	frames(H, 1)
	eq(#campaign_records(H), 1, "read on the briefing's own second frame")
end)

test("briefing_left_after_one_frame_is_never_read", function(W)
	-- QA TA-6: a briefing left before its second frame is not read (the stand-in's pools are not
	-- live there, so a read would be recorded as fatal).
	local H = campaign_boot(W)
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 3)
	local r = campaign_records(H)
	eq(#r, 1, "only the red alert record")
	eq(r[1].screen, "red_alert", "screen")
end)

test("red_alert_record_survives_the_skip_leaving_at_once", function(W)
	-- QA CR-1/SL-1/TA-2/XFA-3/XFN-1: the skip posts ENTER_GAME on the screen's first frame and
	-- the engine is in gameplay on the next one.
	local H = campaign_boot(W, { skip_briefing = true })
	frames(H, 1)
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	eq(W.posted[#W.posted], "GS_EVENT_ENTER_GAME", "the skip left")
	W.state, W.in_mission = "GS_STATE_GAME_PLAY", true
	frames(H, 2)
	local r = campaign_records(H)
	eq(#r, 1, "one record")
	eq(r[1].screen, "red_alert", "red alert")
	eq(r[1].ships, nil, "no pools")
end)

test("debriefing_record_is_taken_on_its_first_frame", function(W)
	-- The bridge's first frame there may be its last (a skip or an agent's Accept). A mission
	-- flagged for no debriefing gives the bridge no frame at all and leaves no record (QA FR-3).
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.mission_file, W.next_mission = "GS_STATE_DEBRIEF", "SM1-01", "SM1-02.fs2"
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	local r = campaign_records(H)
	eq(#r, 1, "taken")
	eq(r[1].screen, "debriefing", "debriefing")
	eq(r[1].next, "SM1-02", "the main branch Accept goes to")
	eq(r[1].ships, nil, "no pools")
end)

test("debriefing_of_the_last_mission_has_a_null_next", function(W)
	-- QA TA-11
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.next_mission = "GS_STATE_DEBRIEF", nil
	frames(H, 1)
	has(table.concat(H.evfile.lines, "\n"), '"next":null', "next is null, not left out")
end)

test("loop_offer_leaves_a_record_with_the_main_branch", function(W)
	-- QA CR-6/SL-6/XFN-9
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.next_mission = "GS_STATE_LOOP_BRIEF", "SM2-01.fs2"
	frames(H, 1)
	local r = campaign_records(H)
	eq(r[1].screen, "loop_brief", "screen")
	eq(r[1].next, "SM2-01", "main branch")
end)

test("returning_from_a_loadout_screen_is_the_same_handoff", function(W)
	-- QA CR-4/SL-5/XFN-9: ship select and back is one briefing; gameplay and back is another.
	local H = campaign_boot(W)
	frames(H, 1)
	W.pools_live = true
	W.state = "GS_STATE_BRIEFING"
	frames(H, 3)
	W.state = "GS_STATE_SHIP_SELECT"
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 3)
	W.state = "GS_STATE_HOTKEY_SCREEN"          -- F3 from a briefing (QA FR-4)
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 3)
	eq(#campaign_records(H), 1, "one record for the visits")
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 1)
	W.state = "GS_STATE_VIEW_MEDALS"
	frames(H, 1)
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 1)
	eq(#campaign_records(H), 2, "one debriefing record")
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 1)
	W.state = "GS_STATE_BRIEFING"
	frames(H, 3)
	eq(#campaign_records(H), 3, "a replayed mission's briefing is a new handoff")
end)

test("no_records_outside_campaign_mode", function(W)
	-- QA CR-13/SL-10: a simulator mission after the campaign is no campaign handoff.
	local H = campaign_boot(W)
	frames(H, 1)
	W.in_campaign = false
	W.state, W.pools_live = "GS_STATE_BRIEFING", true
	frames(H, 3)
	W.state = "GS_STATE_DEBRIEF"
	frames(H, 1)
	eq(#campaign_records(H), 0, "none")
end)

test("a_failing_record_counts_one_error", function(W)
	-- QA XFA-11: the timer dispatcher notes the error; the record adds no second count.
	local H = campaign_boot(W)
	frames(H, 1)
	W.state, W.pools_live = "GS_STATE_BRIEFING", true
	mn.getMissionFilename = function() error_raise_for_test() end
	frames(H, 3)
	eq(H.errors, 1, "one error")
	eq(H.faults.timer ~= nil, true, "and a fault record (issue #105)")
end)

-- QA XA-3: a debriefing whose record failed, and was left before the third try.
test("a_debriefing_record_that_fails_leaves_a_fault_record", function(W)
	local H = campaign_boot(W)
	frames(H, 1)
	W.state = "GS_STATE_DEBRIEF"
	mn.getMissionFilename = function() error_raise_for_test() end
	frames(H, 1)
	W.state = "GS_STATE_MAIN_MENU"
	frames(H, 1)
	eq(#campaign_records(H), 0, "no campaign record"); eq(H.faults.state ~= nil, true, "a fault record")
end)
-- ---- issue #63: multiplayer startup leftovers --------------------------------------------------

test("multiplayer_red_alert_skip_commits_like_the_screens_continue", function(W)
	-- red_alert_button_pressed calls multi_ts_commit_pressed() in multiplayer; commitToMission
	-- makes that call there (ui.cpp). Posting ENTER_GAME would skip the multiplayer commit.
	local H = boot(W, { skip_briefing = true, multi_role = "host" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 3)
	eq(W.committed, true, "committed")
	eq(#W.posted, 0, "no ENTER_GAME posted")
	eq(H.switch_status.skip_briefing, "done", "status")
end)

test("multiplayer_red_alert_commit_refused_is_reported", function(W)
	ui.Briefing.commitToMission = function() return COMMIT_FAIL end
	local H = boot(W, { skip_briefing = true, multi_role = "client" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	has(H.switch_status.skip_briefing, "failed: commitToMission -> COMMIT_FAIL")
end)

test("single_player_red_alert_skip_still_posts_enter_game", function(W)
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	eq(W.committed, nil, "no commit in single player")
	eq(W.posted[1], "GS_EVENT_ENTER_GAME", "the screen's single-player event")
end)

test("host_launch_without_multisync_is_reported_not_fatal", function(W)
	-- QA CR-1/SL-2/XFA-1: an engine before FSO PR #6077 has no ui.MultiSync; the old `and` guard
	-- read it and ended the session.
	rawset(ui, "MultiSync", nil)
	local H = boot(W, { multi_launch = true, multi_role = "host" })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 2)
	eq(W.countdowns, nil, "no countdown")
	eq(H.errors, 1, "reported")
	has(H.last_error, "no ui.MultiSync.startCountdown", "names the missing function")
end)

test("old_guard_shape_is_fatal_in_the_stand_in", function(W)
	-- QA SL-3: the stand-in now catches the very guard #63 removed.
	rawset(ui, "MultiSync", nil)
	local _ = ui.MultiSync and ui.MultiSync.startCountdown
	truthy(W.fatal and string.find(W.fatal, "ui.MultiSync", 1, true), "guard read recorded")
	W.fatal = nil
end)

test("a_mission_carrying_client_that_is_not_the_host_leaves_launch_alone", function(W)
	-- QA XFA-4: Launch is the host's (multiui.cpp asserts it).
	W.mp_status = "MULTIPLAYER_CLIENT"
	local H = boot(W, { multi_launch = true, multi_role = "client" })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 2)
	eq(W.countdowns, nil, "no countdown")
	eq(H.errors, 0, "not an error")
end)

test("client_that_hosts_a_standalone_game_launches", function(W)
	W.mp_status = "MULTIPLAYER_HOST"
	local H = boot(W, { multi_launch = true, multi_role = "client" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	eq(W.countdowns, 1, "countdown")
end)

test("a_session_without_a_role_in_a_multiplayer_game_commits_as_multiplayer", function(W)
	-- QA WP-2: the engine's own answer, not the session's role.
	W.mp_status = "MULTIPLAYER_MASTER"
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 3)
	eq(W.committed, true, "committed"); eq(#W.posted, 0, "no ENTER_GAME posted")
end)

test("a_client_that_is_not_the_host_commits_as_multiplayer_at_red_alert", function(W)
	-- QA FR4-1: the value a plain client reads
	W.mp_status = "MULTIPLAYER_CLIENT"
	local H = boot(W, { skip_briefing = true, multi_role = "client" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 3)
	eq(W.committed, true, "committed"); eq(#W.posted, 0, "no ENTER_GAME posted")
end)

test("a_role_less_multiplayer_briefing_on_an_old_engine_is_refused", function(W)
	-- QA FR4-2: the old-engine refusal asks the engine, not the role
	COMMIT_SUCCESS = nil
	local n = 0
	ui.Briefing.commitToMission = function() n = n + 1 return 0 end
	W.mp_status = "MULTIPLAYER_MASTER"
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 6)
	has(H.switch_status.skip_briefing, "predates the multiplayer commit")
	eq(n, 0, "never committed")
end)

test("launch_with_multisync_but_no_start_countdown_is_reported_not_fatal", function(W)
	-- QA WP-3(a)
	rawset(ui.MultiSync, "startCountdown", nil)
	W.mp_status = "MULTIPLAYER_HOST"
	local H = boot(W, { multi_launch = true, multi_role = "host" })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 1)
	W.state = "GS_STATE_MULTI_MISSION_SYNC"
	frames(H, 1)
	has(H.last_error, "no ui.MultiSync.startCountdown")
	eq(W.countdowns or 0, 0, "no countdown")
end)

test("skip_briefing_without_the_briefing_library_is_reported_not_fatal", function(W)
	-- QA WP-3(b)
	rawset(ui, "Briefing", nil)
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 5)
	has(H.switch_status.skip_briefing, "no ui.Briefing.commitToMission")
end)

test("an_unreadable_member_list_is_said_at_init", function(W)
	-- QA WP-1: every optional-name check would otherwise read "missing" without saying why.
	local mt = getmetatable(ba)
	rawset(mt, "__ademembers", nil)
	local H = boot(W)
	has(H.last_error, "member lists cannot be read")
end)

test("a_readable_member_list_says_nothing_at_init", function(W)
	local H = boot(W)
	eq(H.errors, 0, "no error")
end)

test("multiplayer_red_alert_commits_once", function(W)
	-- QA SL-4: frames after the commit must not commit again.
	local n = 0
	ui.Briefing.commitToMission = function() n = n + 1 return COMMIT_SUCCESS end
	local H = boot(W, { skip_briefing = true, multi_role = "host" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 5)
	eq(n, 1, "one commit")
end)

test("multiplayer_commit_refusals_other_than_fail_are_reported", function(W)
	-- QA SL-5: the engine has several multiplayer refusals.
	ui.Briefing.commitToMission = function() return "COMMIT_MULTI_NO_PRIMARY" end
	local H = boot(W, { skip_briefing = true, multi_role = "host" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	has(H.switch_status.skip_briefing, "failed: commitToMission -> COMMIT_MULTI_NO_PRIMARY")
end)

test("old_numeric_commit_success_counts", function(W)
	-- QA XFA-2: builds from before 23.0 to 2024-04-17 returned 0 for success, and had no
	-- COMMIT_SUCCESS global (QA FR2-1: the test models that era).
	COMMIT_SUCCESS = nil
	ui.Briefing.commitToMission = function() return 0 end
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 6)
	eq(H.switch_status.skip_briefing, "done", "done")
end)

test("briefing_skip_without_commit_is_reported_not_fatal", function(W)
	rawset(ui.Briefing, "commitToMission", nil)
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 6)
	has(H.switch_status.skip_briefing, "no ui.Briefing.commitToMission")
end)

test("fiction_skip_without_mn_names_is_reported_not_fatal", function(W)
	rawset(mn, "hasCommandBriefing", nil)
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_FICTION_VIEWER"
	frames(H, 2)
	has(H.switch_status.skip_command_briefing, "no mn.hasCommandBriefing")
	eq(#W.posted, 0, "screen left up")
end)

test("lib_has_answers_absent_for_a_virtual_variable", function(W)
	-- QA FR-5: ADE keeps virtual variables out of the member list; the stand-in must too.
	local H = boot(W)
	eq(H.lib_has(ui.PilotSelect, "WarningCount"), false, "virtual variable")
	eq(H.lib_has(ui.PilotSelect, "createPilot"), true, "function")
	eq(H.lib_has(ui, "PilotSelect"), true, "sublibrary")
end)

test("commit_with_no_result_is_reported_unconfirmed_not_done", function(W)
	-- QA FR-1: builds from 2022-09-22 to a commit before 23.0 return nothing and have no
	-- COMMIT_SUCCESS; nil == nil used to read as success.
	COMMIT_SUCCESS = nil
	ui.Briefing.commitToMission = function() return nil end
	local H = boot(W, { skip_briefing = true })
	W.state = "GS_STATE_BRIEFING"
	frames(H, 6)
	has(H.switch_status.skip_briefing, "unconfirmed:", "says it cannot tell")
	W.state = "GS_STATE_GAME_PLAY"
	frames(H, 1)
	eq(H.switch_status.skip_briefing, "done", "gameplay confirms it")
end)

test("command_briefing_skip_without_is_red_alert_mission_is_reported_not_fatal", function(W)
	-- QA FR2-2: the one name that skip reads.
	rawset(mn, "isRedAlertMission", nil)
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	has(H.switch_status.skip_command_briefing, "no mn.isRedAlertMission (2020-08)")
	eq(#W.posted, 0, "screen left up")
end)

test("multiplayer_skip_refuses_an_engine_before_the_multiplayer_commit", function(W)
	-- QA FR-7: COMMIT_SUCCESS arrived with the multiplayer commit (002783ce7c).
	COMMIT_SUCCESS = nil
	local n = 0
	ui.Briefing.commitToMission = function() n = n + 1 return 0 end
	local H = boot(W, { skip_briefing = true, multi_role = "host" })
	W.state = "GS_STATE_RED_ALERT"
	frames(H, 1)
	has(H.switch_status.skip_briefing, "predates the multiplayer commit", "reported")
	eq(n, 0, "no single-player commit in a multiplayer game")
end)

test("command_briefing_skip_needs_only_is_red_alert_mission", function(W)
	-- QA FR-2: an engine with isRedAlertMission (2020-08) but not hasCommandBriefing (2022-08)
	-- still skips a command briefing.
	rawset(mn, "hasCommandBriefing", nil)
	local H = boot(W, { skip_command_briefing = true })
	W.state = "GS_STATE_CMD_BRIEF"
	frames(H, 1)
	eq(W.posted[1], "GS_EVENT_START_BRIEFING", "skipped")
	eq(H.switch_status.skip_command_briefing, "done", "done")
end)

test("stand_in_libraries_are_strict_like_the_engine", function(W)
	-- The guard against a repeat of issue #63's mistake: a missing ba/ui name is fatal here too.
	local _ = ui.NoSuchLibrary
	truthy(W.fatal and string.find(W.fatal, "ui.NoSuchLibrary", 1, true), "ui read recorded")
	W.fatal = nil
	_ = ba.noSuchFunction
	truthy(W.fatal and string.find(W.fatal, "ba.noSuchFunction", 1, true), "ba read recorded")
	W.fatal = nil
end)


-- ---- runner -----------------------------------------------------------------------------------

if arg[2] == "--list" then
	for _, name in ipairs(ORDER) do print(name) end
	os.exit(0)
end
local fn = T[arg[2]]
if not fn then
	io.stderr:write("no test named " .. tostring(arg[2]) .. "\n")
	os.exit(2)
end
local W = stubs.install()
local ok, err = pcall(fn, W)
stubs.restore()
if ok and W.fatal then ok, err = false, "bridge called the fatal error(): " .. W.fatal end
if not ok then
	io.stderr:write(tostring(err) .. "\n")
	os.exit(1)
end
print("ok " .. arg[2])
