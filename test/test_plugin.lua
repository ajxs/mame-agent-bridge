-- SPDX-License-Identifier: GPL-3.0-or-later
-- copyright-holders: ajxs
--
-- Runs plugins/agentbridge/init.lua against stubbed MAME APIs, feeding it
-- requests through a fake socket and checking the JSON replies. Catches
-- runtime bugs in the handlers, not just syntax errors.

-- This repo is normally symlinked into MAME as plugins/agentbridge, but it can
-- also sit anywhere on its own, so locate MAME's bundled dkjson rather than
-- assuming a fixed layout. Set MAME_PLUGINS to point at it explicitly.
local here = arg[0]:match("(.*)[/\\]") or "."

local function readable(path)
	local f = io.open(path, "r")
	if f then f:close() return true end
	return false
end

-- build the list with inserts: a nil first element would make ipairs stop dead
local candidates = {}
local function candidate(dir) if dir then candidates[#candidates + 1] = dir end end
candidate(os.getenv("MAME_PLUGINS"))
candidate(here .. "/../..")               -- reached via mame/plugins/agentbridge/test
candidate(here .. "/../../mame/plugins")
if os.getenv("HOME") then candidate(os.getenv("HOME") .. "/src/mame/plugins") end

local json
for _, dir in ipairs(candidates) do
	if readable(dir .. "/json/init.lua") then
		package.path = dir .. "/json/?.lua;" .. package.path
		json = require("init")
		break
	end
end
if not json then
	io.stderr:write("cannot find MAME's json plugin (dkjson).\n" ..
			"Set MAME_PLUGINS to your MAME plugins directory, e.g.\n" ..
			"  MAME_PLUGINS=~/src/mame/plugins lua test/test_plugin.lua\n")
	os.exit(1)
end
package.loaded["json"] = json

----------------------------------------------------------------------
-- fake socket
----------------------------------------------------------------------
local sock_in, sock_out, sock_open_calls = {}, {}, 0

local function make_socket()
	return {
		open = function (self, path)
			sock_open_calls = sock_open_calls + 1
			self.path = path
			return nil            -- nil == success, matching emu_file:open
		end,
		close = function () end,
		read = function (_, n)
			if #sock_in == 0 then return "" end
			return table.remove(sock_in, 1)
		end,
		write = function (_, str)
			sock_out[#sock_out + 1] = str
			return #str
		end,
	}
end

----------------------------------------------------------------------
-- stub MAME globals
----------------------------------------------------------------------
local periodic_fn, reset_fn, stop_fn
local printed = {}
local fake_ticks = 0

local memory_store = {}
local mem_reads, mem_writes = {}, {}

local commands_run = {}
local console = { "MAME debugger", "Stopped at breakpoint 1" }

emu = {
	file = function () return make_socket() end,
	register_periodic = function (fn) periodic_fn = fn end,
	add_machine_reset_notifier = function (fn) reset_fn = fn; return {} end,
	add_machine_stop_notifier = function (fn) stop_fn = fn; return {} end,
	print_error = function (s) printed[#printed + 1] = "E: " .. s end,
	print_info = function (s) printed[#printed + 1] = "I: " .. s end,
	print_verbose = function (s) printed[#printed + 1] = "V: " .. s end,
	osd_ticks = function () return fake_ticks end,
	osd_ticks_per_second = function () return 1000000 end,
	symbol_table = function (_)
		return {
			memory_value = function (_, name, space, offset, size, disable_se)
				-- MAME's expression_get_space raises on an unresolvable tag
				if space ~= "m" and name and not manager.machine.devices[name] then
					error("unable to resolve tag: " .. tostring(name), 0)
				end
				mem_reads[#mem_reads + 1] = { name = name, space = space, offset = offset, se = disable_se }
				return memory_store[offset] or (0x41 + (offset % 26))
			end,
			set_memory_value = function (_, name, space, offset, size, value, disable_se)
				mem_writes[#mem_writes + 1] = { offset = offset, value = value, se = disable_se }
				memory_store[offset] = value
			end,
		}
	end,
	parsed_expression = function (_, expr, base)
		return { execute = function () return 0xC000 end, original_string = expr }
	end,
}

local function make_state()
	return {
		PC = { symbol = "PC", value = 0x4A12, visible = true, writeable = true },
		A  = { symbol = "A",  value = 0x03,   visible = true, writeable = true },
		HIDDEN = { symbol = "HIDDEN", value = 0, visible = false, writeable = false },
	}
end

local bp_next, wp_next = 0, 0
local bps, wps = {}, {}

local maincpu
maincpu = {
	tag = ":maincpu",
	shortname = "hd6303y",
	spaces = { program = { name = "program" }, data = { name = "data" } },
	state = make_state(),
	debug = {
		step = function (_, n) commands_run[#commands_run + 1] = "step:" .. tostring(n) end,
		go = function () commands_run[#commands_run + 1] = "go" end,
		bpset = function (_, addr, cond, action)
			bp_next = bp_next + 1
			bps[bp_next] = { index = bp_next, address = addr, enabled = true,
					condition = cond or "", action = action or "" }
			return bp_next
		end,
		bpclear = function (_, idx)
			if idx then bps[idx] = nil; return true end
			bps = {}; return true
		end,
		bplist = function () return bps end,
		wpset = function (_, space, wtype, addr, len, cond, action)
			wp_next = wp_next + 1
			wps[wp_next] = { index = wp_next, address = addr, length = len, type = wtype,
					enabled = true, condition = cond or "", action = action or "" }
			return wp_next
		end,
		wpclear = function (_, idx)
			if idx then wps[idx] = nil; return true end
			wps = {}; return true
		end,
		wplist = function () return wps end,
	},
}

local input_events = {}
local function make_field(name, mask)
	return {
		name = name, mask = mask, maxvalue = 1, defvalue = 0,
		set_value = function (_, v) input_events[#input_events + 1] = name .. "=" .. tostring(v) end,
		clear_value = function () input_events[#input_events + 1] = name .. ":clear" end,
	}
end

local saved_files = {}
local image_events = {}
local midiin_image = {
	instance_name = "midiin", image_type_name = "midiin",
	exists = false, filename = nil, is_reset_on_load = false,
	load = function (self, path)
		if path:match("%.bad$") then return "unsupported format" end
		image_events[#image_events + 1] = "load:" .. path
		self.exists = true; self.filename = path
		return nil
	end,
	unload = function (self) image_events[#image_events + 1] = "unload"; self.exists = false end,
}

manager = {
	machine = {
		devices = { [":maincpu"] = maincpu },
			images = { [":mdin:midiin:midiinimg"] = midiin_image },
		memory = { regions = { [":maincpu"] = { size = 32768, bitwidth = 8, endianness = "big" } } },
		ioport = { ports = { [":PANEL"] = { tag = ":PANEL",
				fields = { EDIT = make_field("EDIT", 1), STORE = make_field("STORE", 2) } } } },
		debugger = {
			command = function (_, text)
				commands_run[#commands_run + 1] = text
				console[#console + 1] = "> " .. text
				console[#console + 1] = "result of " .. text
			end,
			consolelog = console,
			execution_state = "stop",
			visible_cpu = maincpu,
		},
		save = function (_, f) saved_files[#saved_files + 1] = "save:" .. f end,
		load = function (_, f) saved_files[#saved_files + 1] = "load:" .. f end,
	},
}

----------------------------------------------------------------------
-- load the plugin
----------------------------------------------------------------------
-- the plugin under test always sits one level up from this script
local plugin = dofile(here .. "/../init.lua")
plugin.startplugin()
assert(periodic_fn, "plugin did not register a periodic callback")
assert(reset_fn, "plugin did not register a reset notifier")
reset_fn()

----------------------------------------------------------------------
-- test driver
----------------------------------------------------------------------
local failures, passes = {}, 0

local function request(cmd, args)
	sock_out = {}
	sock_in[#sock_in + 1] = json.encode({ id = 1, cmd = cmd, args = args or {} }) .. "\n"
	periodic_fn()
	local raw = table.concat(sock_out)
	if raw == "" then return nil, "no reply" end
	local decoded = json.decode(raw)
	if not decoded then return nil, "unparseable reply: " .. raw end
	return decoded
end

local function check(label, cond, detail)
	if cond then
		passes = passes + 1
		print("[PASS] " .. label)
	else
		failures[#failures + 1] = label
		print("[FAIL] " .. label .. "  -- " .. tostring(detail))
	end
end

local function ok_request(label, cmd, args, verify)
	local res, err = request(cmd, args)
	if not res then
		check(label, false, err)
		return
	end
	if not res.ok then
		check(label, false, "error: " .. tostring(res.error))
		return
	end
	local good, detail = true, nil
	if verify then good, detail = verify(res.result) end
	check(label, good, detail or json.encode(res.result))
end

print("=== agentbridge Lua plugin ===")
check("listener opened", sock_open_calls == 1, "open calls: " .. sock_open_calls)

ok_request("ping", "ping", {}, function (r) return r.pong == true end)

ok_request("status", "status", {}, function (r)
	return r.state == "stop" and r.cpu == ":maincpu" and r.pc == 0x4A12, json.encode(r)
end)

ok_request("cpus", "cpus", {}, function (r)
	return r.cpus and #r.cpus == 1 and r.cpus[1].tag == ":maincpu" and #r.cpus[1].spaces == 2
end)

ok_request("regions", "regions", {}, function (r)
	return r.regions and r.regions[1].size == 32768 and r.regions[1].bitwidth == 8
end)

ok_request("registers hides invisible entries", "registers", {}, function (r)
	if not r.registers then return false end
	local names = {}
	for _, e in ipairs(r.registers) do names[e.name] = true end
	return names.PC and names.A and not names.HIDDEN, json.encode(r.registers)
end)

mem_reads = {}
ok_request("read returns hex", "read", { addr = 0xC000, len = 4 }, function (r)
	return #r.data == 8 and r.addr == 0xC000, json.encode(r)
end)
check("read is side-effect-free by default", mem_reads[1] and mem_reads[1].se == true,
		mem_reads[1] and tostring(mem_reads[1].se))

mem_reads = {}
request("read", { addr = 0xC000, len = 1, side_effects = true })
check("read honours side_effects=true", mem_reads[1] and mem_reads[1].se == false,
		mem_reads[1] and tostring(mem_reads[1].se))

ok_request("read clamps oversized length", "read", { addr = 0, len = 999999 }, function (r)
	return r.len == 8192, "len=" .. tostring(r.len)
end)

mem_writes = {}
ok_request("write parses hex string", "write", { addr = 0x100, data = "3e01c9" }, function (r)
	return r.written == 3
end)
check("write stored correct bytes",
		#mem_writes == 3 and mem_writes[1].value == 0x3e and mem_writes[3].value == 0xc9,
		json.encode(mem_writes))

ok_request("expr", "expr", { expression = "pc" }, function (r) return r.value == 0xC000 end)

commands_run = {}
ok_request("command returns output", "command", { text = "help" }, function (r)
	return r.output and #r.output == 2 and r.output[2] == "result of help"
end)

ok_request("console", "console", { since = 0 }, function (r)
	return r.lines and #r.lines > 0 and r.seq ~= nil
end)

commands_run = {}
ok_request("step", "step", { count = 3 }, function (r) return r.scheduled == "step" end)
check("step called device_debug:step(3)", commands_run[1] == "step:3", json.encode(commands_run))

commands_run = {}
ok_request("over routes through console", "over", { count = 2 }, function (r) return r.scheduled == "over" end)
check("over emits HEX count", commands_run[1] == "over 2", json.encode(commands_run))

commands_run = {}
ok_request("out", "out", {}, function (r) return r.scheduled == "out" end)
check("out issued 'out'", commands_run[1] == "out", json.encode(commands_run))

ok_request("run", "run", {}, function (r) return r.scheduled == "run" end)
check("run set execution_state", manager.machine.debugger.execution_state == "run",
		manager.machine.debugger.execution_state)

ok_request("stop", "stop", {}, function (r) return r.state == "stop" end)
check("stop set execution_state", manager.machine.debugger.execution_state == "stop",
		manager.machine.debugger.execution_state)

-- Debugger command numbers are parsed as expressions with a HEX default base,
-- so decimal formatting silently relocates every address.
commands_run = {}
ok_request("run to address", "run", { addr = 0x4A12 }, function (r) return r.scheduled == "run" end)
check("run addr emits HEX not decimal", commands_run[1] == "go 4A12", json.encode(commands_run))

commands_run = {}
ok_request("disasm", "disasm", { addr = 0x7D30, len = 0x40, file = "/tmp/x.asm" }, nil)
check("disasm emits HEX address and length",
		commands_run[1] == "dasm /tmp/x.asm,7D30,40,0", json.encode(commands_run))

ok_request("bpset", "bpset", { addr = 0x4A12, condition = "A==3" }, function (r)
	return r.index == 1 and r.addr == 0x4A12
end)
ok_request("bplist", "bplist", {}, function (r)
	return r.breakpoints and r.breakpoints[1].addr == 0x4A12 and r.breakpoints[1].condition == "A==3"
end)
ok_request("bpclear one", "bpclear", { index = 1 }, function (r) return r.cleared ~= nil end)
ok_request("bplist empty after clear", "bplist", {}, function (r)
	return r.breakpoints == nil or #r.breakpoints == 0
end)

local res
ok_request("wpset", "wpset", { addr = 0xC000, len = 2, type = "w" }, function (r)
	return r.index == 1 and r.len == 2 and r.type == "w"
end)
ok_request("wplist", "wplist", {}, function (r)
	return r.watchpoints and r.watchpoints[1].addr == 0xC000 and r.watchpoints[1].len == 2
end)
res = request("wpset", { addr = 0, space = "nope" })
check("wpset rejects bad space", res and res.ok == false, json.encode(res))

-- these three killed a live MAME: nil action -> std::string_view(nullptr)
ok_request("bpset with no action survives", "bpset", { addr = 0x4A12 }, function (r)
	return r.index ~= nil
end)
ok_request("wpset with no action survives", "wpset", { addr = 0xC000 }, function (r)
	return r.index ~= nil
end)
ok_request("wplist passes an address space", "wplist", {}, function (r)
	return r.watchpoints ~= nil
end)

ok_request("inputs", "inputs", {}, function (r)
	return r.ports and r.ports[1].port == ":PANEL" and #r.ports[1].fields == 2
end)

input_events = {}
ok_request("input_set", "input_set", { port = ":PANEL", field = "EDIT", value = 1 })
ok_request("input_clear", "input_clear", { port = ":PANEL", field = "EDIT" })
check("input events fired", input_events[1] == "EDIT=1" and input_events[2] == "EDIT:clear",
		json.encode(input_events))

saved_files = {}
ok_request("images lists devices", "images", {}, function (r)
	return r.images and r.images[1].type == "midiin"
end)
ok_request("image_load", "image_load",
		{ device = ":mdin:midiin:midiinimg", file = "/tmp/x.mid" }, function (r)
	return r.loaded == true
end)
check("image_load reached the device", image_events[1] == "load:/tmp/x.mid",
		json.encode(image_events))
res = request("image_load", { device = ":mdin:midiin:midiinimg", file = "/tmp/x.bad" })
check("image_load surfaces load failure", res and res.ok == false, json.encode(res))
res = request("image_load", { device = ":nope", file = "/tmp/x.mid" })
check("image_load rejects unknown device", res and res.ok == false, json.encode(res))
ok_request("image_unload", "image_unload", { device = ":mdin:midiin:midiinimg" })

ok_request("state_save", "state_save", { file = "a.sta" }, function (r) return r.scheduled == "save" end)
ok_request("state_load", "state_load", { file = "a.sta" }, function (r) return r.scheduled == "load" end)
check("save/load reached machine", saved_files[1] == "save:a.sta" and saved_files[2] == "load:a.sta",
		json.encode(saved_files))

-- error handling: a bad request must be reported, not fatal
res = request("no_such_command", {})
check("unknown command -> ok=false", res and res.ok == false and res.error ~= nil, json.encode(res))

res = request("read", { addr = 0, len = 4, cpu = ":nonexistent" })
check("bad cpu tag -> ok=false", res and res.ok == false, json.encode(res))

res = request("bpset", {})
check("missing addr -> ok=false", res and res.ok == false, json.encode(res))

sock_out = {}
sock_in[#sock_in + 1] = "this is not json\n"
periodic_fn()
check("malformed line -> error reply, no crash", #sock_out > 0, "no reply emitted")

res = request("status", {})
check("plugin still alive after errors", res and res.ok == true, json.encode(res))

-- multiple requests arriving in one TCP segment must all be handled
sock_out = {}
sock_in[#sock_in + 1] =
		json.encode({ id = 10, cmd = "ping", args = {} }) .. "\n" ..
		json.encode({ id = 11, cmd = "status", args = {} }) .. "\n"
periodic_fn()
local replies = 0
for _ in table.concat(sock_out):gmatch("\n") do replies = replies + 1 end
check("pipelined requests both answered", replies == 2, "got " .. replies .. " replies")

-- a request split across two reads must be buffered, not dropped
sock_out = {}
local whole = json.encode({ id = 12, cmd = "ping", args = {} }) .. "\n"
sock_in[#sock_in + 1] = whole:sub(1, 10)
periodic_fn()
check("partial request produces no premature reply", #sock_out == 0, table.concat(sock_out))
sock_in[#sock_in + 1] = whole:sub(11)
periodic_fn()
check("buffered request completes", #sock_out > 0 and json.decode(table.concat(sock_out)).ok == true,
		table.concat(sock_out))

-- idle client should trigger a fresh listener rather than locking others out
local before = sock_open_calls
fake_ticks = fake_ticks + (200 * 1000000)   -- 200 simulated seconds
periodic_fn()
check("idle client triggers relisten", sock_open_calls == before + 1,
		"open calls " .. before .. " -> " .. sock_open_calls)

print()
if #failures > 0 then
	print(string.format("FAILED (%d of %d): %s", #failures, #failures + passes, table.concat(failures, ", ")))
	os.exit(1)
end
print(string.format("All %d checks passed.", passes))
