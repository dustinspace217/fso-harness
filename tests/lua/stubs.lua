-- Stand-ins for the engine's Lua libraries (cf, mn, ba, hv, ui and a few globals), so the bridge
-- can run under plain luajit (QA finding TA-10: the bridge had no unit tier). Each test builds a
-- fresh world with stubs.install(), loads a fresh copy of the bridge, then drives H.frame().
--
-- Fidelity notes, each taken from the engine source (fs2open code/scripting/api):
--   * cf.renameFile returns true on FAILURE and false on success (cfile.cpp returns
--     cf_rename(...) != 0, and CF_RENAME_SUCCESS is 0; probed on the engine 2026-10-12). The stub
--     copies that, so bridge code that trusts the return value fails here as it would there.
--   * The name indexers (mn.Events, mn.Wings, mn.ShipRegistry, mn.Goals) fall back to atoi(name)
--     as a 1-based index, and return an invalid handle for anything else (mission.cpp).
--   * The global error() is the engine's fatal ba.error (forwarders.lua). The stub records any
--     call in world.fatal so a test fails if the bridge ever calls it.
--   * Lists are userdata (newproxy) because Lua 5.1 tables ignore __len, and the bridge uses #.
--   * Reading a field a handle does not have is an engine-raised error, which pcall cannot catch
--     under -noninteractive (probe results; CLAUDE.md). Stub handles are strict: such a read
--     records world.fatal, so the test fails even when the bridge's pcall swallows the error
--     (QA finding TA2-2).
local M = {}

local real_error = error

-- Make `t` a strict handle: reading a key it does not hold is fatal (see the note above). Keys
-- passed to M.unset read as nil instead, for fields the engine reports as nil.
local function strict(t, what)
	local nils = {}
	return setmetatable(t, { nils = nils, __index = function(_, k)
		if nils[k] then return nil end
		local msg = "read missing field " .. tostring(k) .. " on " .. what
		if M.world and not M.world.fatal then M.world.fatal = msg end
		real_error(msg, 2)
	end })
end

-- Give handle `h` a field that exists but reads nil (e.g. an unreadable value).
function M.unset(h, key)
	rawset(h, key, nil)
	getmetatable(h).nils[key] = true
end

-- Return an invalid handle: isValid() false and nothing else.
local function invalid()
	return strict({ isValid = function() return false end }, "an invalid handle")
end

-- Wrap a plain table as a valid handle.
function M.handle(t)
	t.isValid = function() return true end
	return strict(t, "handle " .. tostring(rawget(t, "Name")))
end

-- An engine-style list: indexable by 1-based number or by name (case-insensitive), with #.
-- by_name=false gives a list that only takes numbers (mn.Ships by number, for example).
function M.list(items, by_name)
	local p = newproxy(true)
	local mt = getmetatable(p)
	mt.__len = function() return #items end
	mt.__index = function(_, key)
		if by_name ~= false and type(key) == "string" then
			for _, it in ipairs(items) do
				if string.lower(it.Name) == string.lower(key) then return it end
			end
			key = tonumber(key) or 0   -- the engine's atoi fallback
		end
		return items[key] or invalid()
	end
	return p
end

-- A team handle. attacks(other) follows the usual IFF: "Hostile" attacks every other team and
-- every other team attacks "Hostile" (team.cpp attacks reads iff_x_attacks_y).
function M.team(name)
	return M.handle({ Name = name, attacks = function(self, other)
		return self.Name ~= other.Name and (self.Name == "Hostile" or other.Name == "Hostile")
	end })
end

-- A ship handle with the fields ship_entry reads.
function M.ship(name, extra)
	local s = M.handle({
		Name = name, HitpointsMax = 100, HitpointsLeft = 50,
		Shields = { CombinedMax = 0, CombinedLeft = 0 },
		Class = { Name = "GTF Ulysses" }, Team = M.team("Friendly"),
		Position = { x = 1, y = 2, z = 3 }, Orders = {}, Target = invalid(),
		-- Fields the situation report reads (ship.cpp ADE_VIRTVARs of the same names).
		WeaponEnergyLeft = 80, WeaponEnergyMax = 100,
		AfterburnerFuelLeft = 25, AfterburnerFuelMax = 100, CountermeasuresLeft = 12,
		SecondaryBanks = M.list({ M.handle({ Name = "bank 1", WeaponClass = { Name = "Harpoon" },
		                                     AmmoLeft = 20 }) }, false),
		getSignature = function() return 1000 + #name end,
		getfvec = function() return { x = 0, y = 0, z = 1 } end,
		isDying = function() return false end,
		getBreedName = function() return "Ship" end,
		firePrimary = function() return 1 end,
		fireSecondary = function() return 0 end,
		fireCountermeasure = function() end,
	})
	for k, v in pairs(extra or {}) do s[k] = v end
	return s
end

-- The dead player's object after the engine deleted its ship: still a valid handle, but retyped
-- to OBJ_GHOST (object.cpp obj_delete; getBreedName gives Object_type_names "Ghost"). Only the
-- generic object fields exist (a subset of them here), so a ship-only read (Name, HitpointsMax,
-- Target, firePrimary) is fatal.
function M.ghost()
	local zero = { x = 0, y = 0, z = 0 }
	return M.handle({
		getBreedName = function() return "Ghost" end,
		getSignature = function() return 1 end,
		Position = zero, HitpointsLeft = 0,
		Orientation = M.handle({ getFvec = function() return zero end }),
		Physics = M.handle({ Velocity = zero, RotationalVelocity = zero,
		                     RotationalVelocityMax = zero }),
	})
end

-- An in-memory folder for one cf path type.
local function folder()
	return {}
end

-- The extensions the engine indexes per path type (cfile.cpp Pathtypes[]): cf cannot open a file
-- with any other extension through that type. Modelled so a test catches a file placed where the
-- engine will never see it (the version file once sat in data/scripts as .txt and read "unknown").
local INDEXED = {
	["data/scripts"] = { ".lua", ".lc", ".fnl" },
	["data/text"] = { ".txt", ".net" },
}

local function indexed(name, path)
	local exts = INDEXED[path]
	if not exts then return true end   -- types not modelled here accept any name
	for _, ext in ipairs(exts) do
		if name:sub(-#ext):lower() == ext then return true end
	end
	return false
end

-- Install fresh globals and return the world table tests inspect and change.
function M.install()
	local W = {
		files = { ["data/cache"] = folder(), ["data/scripts"] = folder(), ["data/text"] = folder() },
		state = "GS_STATE_GAME_PLAY", in_mission = true, mission_time = 10,
		sexps = {}, sexp_results = {}, runs = {}, posted = {}, printed = {},
		control_mode = "NORMAL", submits = {}, fatal = nil,
		frametime_overall = 100, mission_frametime = 0.02, real_frametime = 0.02, listed = {},
	}
	M.world = W
	local function dir(path)
		local d = W.files[path]
		if not d then real_error("stub cf: unknown path " .. tostring(path)) end
		return d
	end

	cf = {
		openFile = function(name, mode, path)
			local d = dir(path)
			if mode == "r" then
				if d[name] == nil or not indexed(name, path) then return invalid() end
				local text = d[name]
				return M.handle({ read = function() return text end, close = function() end })
			end
			local buf = {}
			-- write returns how many pieces it wrote, flush whether buffered data reached the disk,
			-- and seek() the bytes taken, as the engine's do (file.cpp). The failure modes, one each:
			-- W.disk_full (nothing fits: write 0), W.flush_fail (the flush fails), W.disk_short (a
			-- large write fills the disk partway: write still counts it, only half is taken)
			local taken = 0
			return M.handle({
				write = function(_, s)
					if W.disk_full then return 0 end
					if W.disk_short then s = string.sub(s, 1, math.floor(#s / 2)) end
					buf[#buf + 1] = s
					taken = taken + #s
					return 1
				end,
				flush = function() return not W.flush_fail end,
				seek = function() return taken end,
				close = function() d[name] = table.concat(buf) end,
			})
		end,
		fileExists = function(name, path) return dir(path)[name] ~= nil end,
		deleteFile = function(name, path)
			local d = dir(path)
			local had = d[name] ~= nil
			d[name] = nil
			return had
		end,
		renameFile = function(old, new, path)
			local d = dir(path)
			if d[old] == nil then return true end   -- engine: failure reads as true
			d[new], d[old] = d[old], nil
			return false                             -- engine: success reads as false
		end,
		-- The engine checks that the filter starts with * and matches folder files with
		-- fnmatch(filter, name) (cfilesystem.cpp cf_get_list_of_files); W.listed records each result.
		listFiles = function(path, filter)
			if string.sub(filter, 1, 1) ~= "*" then real_error("stub cf: filter must start with *") end
			local pat = "^" .. string.gsub(filter, "[%^%$%(%)%%%.%[%]%+%-%?%*]", function(c)
				if c == "*" then return ".*" end
				if c == "?" then return "." end
				return "%" .. c
			end) .. "$"
			local out = {}
			for name in pairs(dir(path)) do
				if string.match(name, pat) then out[#out + 1] = name end
			end
			W.listed[#W.listed + 1] = out
			return out
		end,
	}

	FLIGHT_CONTROL_NORMAL, FLIGHT_CONTROL_LUA_FULL = "NORMAL", "FULL"
	COMMIT_SUCCESS, COMMIT_FAIL = "COMMIT_SUCCESS", "COMMIT_FAIL"
	COMMIT_MULTI_PLAYERS_NO_SHIPS = "COMMIT_MULTI_PLAYERS_NO_SHIPS"

	ba = {
		-- the engine's text by id; the stub's strings.tbl is the English text itself
		XSTR = function(text, id, tstrings) W.xstr_args = { text, id, tstrings } return text end,
		getCurrentGameState = function() return M.handle({ Name = W.state }) end,
		-- names resolve ignoring case, and Name is the engine's own spelling
		-- (gameseq_get_event_idx uses stricmp; gameevent.Name is GS_event_text)
		GameEvents = setmetatable({}, { __index = function(_, k)
			if string.match(string.upper(k), "^GS_EVENT_") then
				return M.handle({ Name = string.upper(k) })
			end
			return invalid()
		end }),
		postGameEvent = function(ev) W.posted[#W.posted + 1] = ev.Name return true end,
		setControlMode = function(mode)
			if mode ~= nil then W.control_mode = mode end
			return W.control_mode
		end,
		getControlInfo = function() W.controls = {} return W.controls end,
		println = function(s) W.printed[#W.printed + 1] = s end,
		getFrametimeOverall = function() return W.frametime_overall end,
		getMissionFrametime = function() return W.mission_frametime end,
		getRealFrametime = function() return W.real_frametime end,
		-- single player unless a test says otherwise; run.lua's boot sets the master of a
		-- -startgame game for a session with a role (base.cpp)
		getCurrentMPStatus = function() return W.mp_status or "SINGLEPLAYER" end,
	}

	-- Sexp stubs record every text they are given; the result comes from W.sexp_results[text]
	-- (default false / 0), or from W.sexp_fn(text) when a test sets one.
	local function sexp_result(text, default)
		W.sexps[#W.sexps + 1] = text
		if W.sexp_fn then return W.sexp_fn(text) end
		local r = W.sexp_results[text]
		if r == nil then return default end
		return r
	end
	W.events = { M.handle({ Name = "Arrival" }), M.handle({ Name = "Destroy Iota" }) }
	W.goals = { M.handle({ Name = "Protect Iota", isGoalSatisfied = 2, Type = "primary" }) }
	W.weapons = {}
	W.ships = { M.ship("Alpha 1"), M.ship("Iota") }
	W.registry = { M.handle({ Name = "Alpha 1" }), M.handle({ Name = "Iota" }),
	               M.handle({ Name = "Gone 1" }) }
	W.wings = { M.handle({ Name = "Alpha" }) }
	mn = {
		isInMission = function() return W.in_mission end,
		getMissionTime = function() return W.mission_time end,
		getMissionFilename = function() return W.mission_file or "sm1-01" end,
		evaluateSEXP = function(t) return sexp_result(t, false) end,
		evaluateNumericSEXP = function(t) return sexp_result(t, 0) end,
		runSEXP = function(t) W.runs[#W.runs + 1] = t return sexp_result(t, true) end,
		hasCommandBriefing = function() return W.cmd_brief == true end,
		isRedAlertMission = function() return W.red_alert == true end,
	}
	-- Lists read W's tables at the moment they are indexed, so tests can change them later.
	setmetatable(mn, { __index = function(_, k)
		if k == "Events" then return M.list(W.events) end
		if k == "Goals" then return M.list(W.goals) end
		if k == "Ships" then return M.list(W.ships) end
		if k == "ShipRegistry" then return M.list(W.registry) end
		if k == "Wings" then return M.list(W.wings) end
		if k == "Weapons" then return M.list(W.weapons, false) end
		-- The engine's mn is a library: a name it lacks is a fatal "Could not find index"
		-- (scripting/ade.cpp), which no pcall catches (QA 2026-12-16 CR-1/TA-1: an `and` guard on
		-- a missing mn name passed here while it would have ended a real session).
		if not W.fatal then W.fatal = "read missing name mn." .. tostring(k) end
		return nil
	end })

	-- engine.addHook records each subscription in W.hooks_added (name -> the bridge's function),
	-- so a test can run a hook as the engine would. The real one raises LuaError for a name it
	-- does not know (engine.cpp:48-50), which under -noninteractive is a C++ exception Lua's pcall
	-- cannot catch: the session ends. So an unknown name is recorded as fatal here (QA TA-2), and
	-- only the gate on switches.hooks (features.scan_bytes) keeps the bridge from it.
	W.hooks_added = {}
	local known_hooks = {}
	for _, n in ipairs({ "On Ship Damage", "On Ship Death Started", "On Ship Arrive", "On Ship Depart",
	                     "On Subsystem Destroyed", "On Message Received", "On HUD Message Received",
	                     "On Mission About To End", "On Load Complete", "On State End",
	                     "On Mission Goal Status Changed" }) do
		known_hooks[n] = true
	end
	-- The real `engine` library is userdata, not a table (probed on a 26.3 build): a bridge check
	-- for type(engine) == "table" installed no hooks at all on a real engine while every test passed.
	-- newproxy(true) gives a userdata whose metatable serves the field the same way.
	engine = newproxy(true)
	getmetatable(engine).__index = { addHook = function(name, fn)
		if not known_hooks[name] then
			if not W.fatal then W.fatal = "addHook with a hook name the engine lacks: " .. tostring(name) end
			return false
		end
		W.hooks_added[name] = fn
		return true
	end }

	W.player = W.ships[1]
	hv = setmetatable({ Submit = function(c) W.submits[#W.submits + 1] = c end }, {
		__index = function(_, k)
			if k == "Player" then return W.player end
			if k == "Text" then return W.popup_text end
			-- Collision hook variables a test sets (W.hv); anything unset reads nil, as the
			-- engine's hv indexer returns nil for a variable this hook did not define.
			if W.hv then return W.hv[k] end
		end })

	W.created, W.selected = {}, {}
	W.created_multi, W.selected_multi = {}, {}
	ui = {
		PilotSelect = {
			createPilot = function(name, multi)
				W.created[#W.created + 1] = name
				W.created_multi[#W.created_multi + 1] = multi == true
				return true
			end,
			selectPilot = function(name, multi)
				W.selected[#W.selected + 1] = name
				W.selected_multi[#W.selected_multi + 1] = multi == true
			end,
			WarningCount = 0, ErrorCount = 0,
		},
		-- multi_ts_commit_pressed: with two players or more (observers not counted) the engine
		-- refuses until the ships are locked, except in a red alert; not in single player
		Briefing = { commitToMission = function()
			W.commit_calls = (W.commit_calls or 0) + 1
			local pilots = 0
			for i = 1, #(W.net_players or {}) do
				if not (W.observers or {})[i] then pilots = pilots + 1 end
			end
			if W.mp_status ~= "SINGLEPLAYER" and W.state ~= "GS_STATE_RED_ALERT" and pilots > 1
				and not W.locked then return COMMIT_MULTI_PLAYERS_NO_SHIPS end
			W.committed = true
			return COMMIT_SUCCESS
		end },
		MultiSync = { startCountdown = function() W.countdowns = (W.countdowns or 0) + 1 end },
		-- Host setup (issue #89): the mission list as net_mission handles, and the commit.
		-- The engine's behaviour the stub keeps: the netgame names a pick only when the test says
		-- the server replied (W.netgame_mission; W.server_confirms == 0 makes the reply
		-- immediate); the commit commits only the mission the netgame names, and only when the
		-- engine's checks pass: W.commit_refused keeps host setup up, as a refusal popup does;
		-- W.on_close runs inside the call (a test runs dialog frames there, as a popup's loop
		-- does); a commit that passes moves the game to the sync screen, possibly with another
		-- mission (W.commit_starts, an engine of 2024-04-02..17).
		MultiHostSetup = {
			NetMissions = setmetatable({}, { __index = function(_, i)
				local f = (W.net_missions or {})[i]
				return { isValid = function() return f ~= nil end, Filename = f,
				         Players = (W.mission_seats or {})[f] or 12 }
			end }),
			NetCampaigns = setmetatable({}, { __index = function(_, i)
				local f = (W.net_campaigns or {})[i]
				return { isValid = function() return f ~= nil end, Filename = f }
			end }),
			closeMultiHostSetup = function(commit)
				W.close_calls = (W.close_calls or 0) + 1
				W.host_setup_closed = commit
				if W.on_close then W.on_close() end
				if W.commit_refused then return end
				W.committed_mission = W.netgame_mission
				if W.commit_starts then W.netgame_mission = W.commit_starts end
				W.state = "GS_STATE_MULTI_MISSION_SYNC"
			end,
		},
		MultiGeneral = {
			-- the sync screen's players (issue #89): W.net_players = { "Ready To Enter Mission", ...}
			-- (nil: this one player, ready); a slot past the list is an invalid handle
			NetPlayers = setmetatable({}, { __index = function(_, i)
				local st = (W.net_players or { "Ready To Enter Mission" })[i]
				return { isValid = function() return st ~= nil end, State = st,
				         Observer = (W.observers or {})[i] == true }
			end }),
			getNetGame = function()
			return setmetatable({
				setMission = function(_, nm)
					W.mission_set = nm.Filename
					W.picks = (W.picks or 0) + 1
					if W.set_mission_fails then return false end
					if W.server_confirms == 0 then W.netgame_mission = nm.Filename end
					return true
				end,
			}, { __index = function(_, k)
				if k == "MissionFilename" then return W.netgame_mission or "" end
				if k == "Locked" and COMMIT_SUCCESS ~= nil then return W.locked == true end
				-- any other name, or Locked on an engine from before it (it came with COMMIT_*)
				W.fatal = W.fatal or ("read netgame." .. tostring(k))
			end,
			-- Locked is the Lock button (multi_ts_lock_pressed): it does nothing from a player who
			-- is not the game's host (or, W.captain, a team's captain), and cannot unlock. Pressed
			-- while a player's machine is not on a briefing screen yet, it crashes that machine
			-- (multi_ts_sync_interface): recorded as W.crashed_player.
			__newindex = function(_, k, v)
				if k ~= "Locked" then W.fatal = "wrote netgame." .. tostring(k) return end
				W.lock_presses = (W.lock_presses or 0) + 1
				local may = W.mp_status == "MULTIPLAYER_HOST" or W.mp_status == "MULTIPLAYER_MASTER"
				if not v or not (may or W.captain) then return end
				for _, st in ipairs(W.net_players or {}) do
					if st == "Slot Ack" or st == "Mission Sync" then W.crashed_player = st end
				end
				W.locked = true
			end })
		end,
		},
		ShipWepSelect = {},
	}

	-- Campaign play (issue #68). The loadout pools read through a pointer the engine sets only
	-- while a briefing is open (common_select_init) and dereferences unchecked (ui.cpp), so a read
	-- with W.pools_live unset is recorded as fatal, as the real read would end the game.
	W.campaign, W.loaded_campaigns = "FreeSpace2", {}
	W.ship_classes = { M.handle({ Name = "GTF Ulysses", AllowedInCampaign = true }),
	                   M.handle({ Name = "GTF Myrmidon", AllowedInCampaign = false }) }
	W.weapon_classes = { M.handle({ Name = "Subach HL-7", AllowedInCampaign = true }),
	                     M.handle({ Name = "Rockeye", AllowedInCampaign = true }) }
	W.in_campaign = true
	W.ship_pool, W.weapon_pool = { 2, -1 }, { 0, 15 }
	local function pool(counts, what)
		return setmetatable({}, { __index = function(_, i)
			if not W.pools_live and not W.fatal then W.fatal = "read " .. what .. " outside a briefing" end
			return counts[i]
		end })
	end
	ui.ShipWepSelect.Ship_Pool = pool(W.ship_pool, "Ship_Pool")
	ui.ShipWepSelect.Weapon_Pool = pool(W.weapon_pool, "Weapon_Pool")
	tb = { ShipClasses = W.ship_classes, WeaponClasses = W.weapon_classes }
	-- loadCampaign stores the name whatever happens, loads, and always posts GS_EVENT_MAIN_MENU
	-- (player.cpp); it returns false only for an invalid player (QA TA-9).
	W.player_handle = M.handle({
		loadCampaign = function(_, name)
			W.loaded_campaigns[#W.loaded_campaigns + 1] = name
			W.campaign = name
			W.posted[#W.posted + 1] = "GS_EVENT_MAIN_MENU"
			return true
		end,
		getCampaignFilename = function() return W.campaign end,
	})
	ba.getCurrentPlayer = function()
		if W.no_player then return invalid() end
		return W.player_handle
	end
	ca = {
		getPrevMissionFilename = function() return W.prev_mission end,
		getNextMissionFilename = function() return W.next_mission end,
	}
	rawset(mn, "isInCampaign", function() return W.in_campaign end)
	-- ca, tb and ui.ShipWepSelect are engine libraries: a name they lack is fatal (QA TA-9).
	for libname, lib in pairs({ ca = ca, tb = tb, ["ui.ShipWepSelect"] = ui.ShipWepSelect }) do
		setmetatable(lib, { __index = function(_, k)
			if not W.fatal then W.fatal = "read missing name " .. libname .. "." .. tostring(k) end
			return nil
		end })
	end
	-- Every engine library stand-in behaves like an ADE library (scripting/ade.cpp): a name it
	-- lacks is the same fatal "Could not find index" as mn's (issue #63: an `and` guard on
	-- ui.MultiSync passed here while it would have ended a real session), and its own functions and
	-- sublibraries are listed in the raw metatable field __ademembers, which H.lib_has reads. Here
	-- that list is the table itself, so a test removes a name with rawset(lib, name, nil) and
	-- adds one by plain assignment. hv stays lenient: the engine's hook-variable indexer really
	-- answers nil for a variable the hook did not set (hookvars.cpp).
	-- The member list holds functions and sublibraries only, as ADE's does: data fields such as
	-- ui.PilotSelect.WarningCount are virtual variables there (__virtvars), so they move out of
	-- the raw table into a lookup the strict __index serves, and read absent to H.lib_has (QA
	-- FR-5). Functions a test assigns later land in the raw table, so they count as members.
	local function library(lib, libname)
		local virt = {}
		for k, v in pairs(lib) do
			if type(v) ~= "function" and type(v) ~= "table" then virt[k] = v end
		end
		for k in pairs(virt) do rawset(lib, k, nil) end
		local mt = getmetatable(lib) or {}
		mt.__ademembers = lib
		local inner = mt.__index
		-- mn's lists (mn.Events ...) come from its own indexer here; in the engine they are
		-- sublibraries in the member list (QA FR2-4). No bridge code asks lib_has for them.
		mt.__index = function(t, k)
			if virt[k] ~= nil then return virt[k] end
			if inner then return inner(t, k) end
			if not W.fatal then W.fatal = "read missing name " .. libname .. "." .. tostring(k) end
			return nil
		end
		mt.__newindex = function(t, k, v)
			if virt[k] ~= nil then virt[k] = v else rawset(t, k, v) end
		end
		return setmetatable(lib, mt)
	end
	for libname, lib in pairs({ ba = ba, ui = ui, cf = cf, mn = mn,
	                            ["ui.PilotSelect"] = ui.PilotSelect, ["ui.Briefing"] = ui.Briefing,
	                            ["ui.MultiSync"] = ui.MultiSync,
	                            ["ui.MultiHostSetup"] = ui.MultiHostSetup,
	                            ["ui.MultiGeneral"] = ui.MultiGeneral }) do
		library(lib, libname)
	end
	getmetatable(engine).__ademembers = getmetatable(engine).__index

	-- The engine's error() is fatal; record it and stop the frame like the engine would.
	error = function(m)
		W.fatal = tostring(m)
		real_error("FATAL error() called: " .. tostring(m))
	end
	return W
end

-- Undo install()'s error override (the runner calls this between tests).
function M.restore()
	error = real_error
end

M.real_error = real_error
return M
