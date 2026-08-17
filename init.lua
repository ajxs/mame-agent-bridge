-- SPDX-License-Identifier: GPL-3.0-or-later
-- copyright-holders: ajxs
--
-- agentbridge
--
-- Exposes the MAME debugger over a line-delimited JSON socket so that an
-- external tool (an MCP server, a script, whatever) can drive it.
--
-- The service is pumped from emu.register_periodic(). That callback is
-- invoked from emulator_info::periodic_check(), which is called both from
-- video.cpp per frame *and* from inside debugger_cpu::wait_for_debugger()'s
-- `while (is_stopped())` loop. That second call site is the important one:
-- it means requests are still serviced while the machine sits halted at a
-- breakpoint, which is exactly when an external analyst wants to poke at it.
--
-- Every request is answered immediately; nothing here ever blocks. Resuming
-- execution (run/step/over/out) only *schedules* the resume -- the machine
-- does not actually move until this callback returns and the wait loop is
-- re-evaluated. Clients must therefore poll `status` to detect the next halt.
--
-- Protocol: one JSON object per line, in and out.
--   -->  {"id":1,"cmd":"read","args":{"addr":49152,"len":16}}
--   <--  {"id":1,"ok":true,"result":{"data":"c9...","addr":49152}}
--   <--  {"id":1,"ok":false,"error":"no such cpu"}

local exports = {
	name = "agentbridge",
	-- Bump on any protocol change. Clients compare against this and warn, so a
	-- MAME left running with a stale copy of this plugin becomes visible
	-- instead of silently producing wrong answers.
	version = "0.2.0",
	description = "JSON debugger bridge for external agents",
	license = "GPL-3.0-or-later",
	author = { name = "ajxs" } }

local agentbridge = exports

local reset_subscription, stop_subscription

function agentbridge.startplugin()
	local json = require("json")

	local DEFAULT_PORT = 8123
	local MAX_READ = 8192       -- cap per-request byte count; we run on the emu thread
	local RX_CHUNK = 4096
	-- Seconds of silence before assuming the client is gone and reopening the
	-- listener. Kept short: a departed client otherwise locks out every future
	-- one for this long, and dropping a merely-idle client is cheap because it
	-- reconnects on its next request.
	local IDLE_TIMEOUT = 15

	local port = DEFAULT_PORT
	do
		local ok, env = pcall(os.getenv, "MAME_AGENTBRIDGE_PORT")
		if ok and env then port = tonumber(env) or port end
	end

	local sock                  -- emu_file wrapping the listening/connected socket
	local rxbuf = ""
	local debugger              -- manager.machine.debugger, nil unless -debug
	local symbols               -- machine-level symbol_table, for debugger-path memory reads
	local console_seq = 0
	local have_client = false   -- true once real request data has arrived
	local last_activity = 0     -- osd_ticks at the last byte received

	local function now_seconds()
		return emu.osd_ticks() / emu.osd_ticks_per_second()
	end

	----------------------------------------------------------------------
	-- socket plumbing
	----------------------------------------------------------------------

	-- posixsocket/winsocket turn an emu_file opened with CREATE into a
	-- listening socket, then *replace* it with the accepted connection on the
	-- first successful read (the listener is closed in the process). So one
	-- open == one client, and picking up a new client means reopening.
	local function listen()
		sock = emu.file("", 7)  -- READ | WRITE | CREATE
		local err = sock:open(string.format("socket.127.0.0.1:%d", port))
		if err then
			emu.print_error(string.format("agentbridge: cannot listen on port %d: %s", port, tostring(err)))
			sock = nil
			return false
		end
		rxbuf = ""
		have_client = false
		last_activity = now_seconds()
		return true
	end

	local function relisten()
		if sock then
			pcall(function () sock:close() end)
			sock = nil
		end
		listen()
	end

	-- emu_file:write may short-write; loop. A zero-length write when we still
	-- have payload left means the peer is gone, so recycle the listener.
	local function send(str)
		if not sock then return false end
		local sent = 0
		while sent < #str do
			local ok, n = pcall(function () return sock:write(str:sub(sent + 1)) end)
			if not ok or not n or n <= 0 then
				relisten()
				return false
			end
			sent = sent + n
		end
		return true
	end

	-- Careful when adding fields to a reply: MAME's json plugin is dkjson,
	-- whose isarray() treats a numeric `n` key as an array-length marker. A
	-- table like {n = 3} encodes as [null,null,null], not {"n":3}. Never use
	-- a bare `n` key in anything encoded here.
	local function reply(id, ok, payload)
		local msg
		if ok then
			msg = { id = id, ok = true, result = payload }
		else
			msg = { id = id, ok = false, error = tostring(payload) }
		end
		local encoded, err = json.stringify(msg)
		if not encoded then
			encoded = string.format('{"id":%s,"ok":false,"error":"encode failed: %s"}',
					tostring(id), tostring(err):gsub('"', "'"))
		end
		send(encoded .. "\n")
	end

	----------------------------------------------------------------------
	-- helpers
	----------------------------------------------------------------------

	local function require_debugger()
		if not debugger then
			error("debugger not enabled -- start MAME with -debug", 0)
		end
		return debugger
	end

	local function cpu_device(tag)
		tag = tag or ":maincpu"
		local dev = manager.machine.devices[tag]
		if not dev then error("no such device: " .. tag, 0) end
		return dev, tag
	end

	local function cpu_debug(tag)
		local dev, resolved = cpu_device(tag)
		local dbg = dev.debug
		if not dbg then
			error("device has no debug interface (not a CPU, or debugger disabled): " .. resolved, 0)
		end
		return dbg, dev, resolved
	end

	local function hex_encode(bytes)
		return table.concat(bytes)
	end

	-- Read via the debugger's own path: honours address translation and,
	-- with disable_se, suppresses read side effects. That matters enormously
	-- on 8-bit synth hardware, where touching a peripheral status register
	-- through a plain space:read_u8() can clear an IRQ latch or pop a FIFO
	-- and silently corrupt the state you were trying to observe.
	local function read_bytes(tag, space, addr, len, side_effects)
		local out = {}
		local disable_se = not side_effects
		for i = 0, len - 1 do
			local v = symbols:memory_value(tag, space, addr + i, 1, disable_se)
			out[#out + 1] = string.format("%02x", v & 0xff)
		end
		return hex_encode(out)
	end

	local function write_bytes(tag, space, addr, hexstr, side_effects)
		local disable_se = not side_effects
		local n = 0
		for byte in hexstr:gmatch("%x%x") do
			symbols:set_memory_value(tag, space, addr + n, 1, tonumber(byte, 16), disable_se)
			n = n + 1
		end
		return n
	end

	local function console_lines(since)
		local log = require_debugger().consolelog
		local last = #log
		since = since or console_seq
		-- The text buffer is a ring; seqnums below its base are gone.
		if since < 0 then since = 0 end
		local lines = {}
		for i = since + 1, last do
			local line = log[i]
			if line then lines[#lines + 1] = line end
		end
		console_seq = last
		return lines, last
	end

	-- Run a debugger console command and hand back whatever it printed.
	local function run_command(text)
		local dbg = require_debugger()
		local before = #dbg.consolelog
		dbg:command(text)
		local lines = {}
		local log = dbg.consolelog
		for i = before + 1, #log do
			local line = log[i]
			if line then lines[#lines + 1] = line end
		end
		console_seq = #log
		return lines
	end

	local function state_entries(dev)
		local out = {}
		local ok = pcall(function ()
			for _, entry in pairs(dev.state) do
				if entry.visible then
					out[#out + 1] = {
						name = entry.symbol,
						value = entry.value,
						writeable = entry.writeable }
				end
			end
		end)
		if not ok then error("device exposes no state registers", 0) end
		return out
	end

	----------------------------------------------------------------------
	-- command handlers
	----------------------------------------------------------------------

	local handlers = {}

	handlers.ping = function ()
		return { pong = true, version = exports.version, debugger = debugger ~= nil }
	end

	handlers.status = function ()
		local dbg = require_debugger()
		local res = { state = dbg.execution_state }
		local cpu = dbg.visible_cpu
		if cpu then
			res.cpu = cpu.tag
			local ok, pc = pcall(function () return cpu.state["PC"].value end)
			if not ok or not pc then
				ok, pc = pcall(function () return cpu.state["CURPC"].value end)
			end
			if ok then res.pc = pc end
		end
		return res
	end

	handlers.cpus = function ()
		local out = {}
		for tag, dev in pairs(manager.machine.devices) do
			if dev.debug then
				local spaces = {}
				for name, _ in pairs(dev.spaces) do spaces[#spaces + 1] = name end
				out[#out + 1] = { tag = tag, name = dev.shortname, spaces = spaces }
			end
		end
		return { cpus = out }
	end

	-- Memory regions are the raw backing images. On a bank-switched 8-bit
	-- machine these let you read the whole ROM regardless of which bank the
	-- CPU currently sees -- usually what you want when reading firmware.
	handlers.regions = function ()
		local out = {}
		for tag, region in pairs(manager.machine.memory.regions) do
			out[#out + 1] = {
				tag = tag, size = region.size,
				bitwidth = region.bitwidth, endianness = region.endianness }
		end
		return { regions = out }
	end

	handlers.registers = function (a)
		local dev = cpu_device(a.cpu)
		return { cpu = a.cpu or ":maincpu", registers = state_entries(dev) }
	end

	handlers.read = function (a)
		local len = math.min(tonumber(a.len) or 16, MAX_READ)
		local tag = a.cpu or ":maincpu"
		local space = a.space or "p"
		local addr = tonumber(a.addr) or 0
		return {
			addr = addr, len = len, space = space, cpu = tag,
			data = read_bytes(tag, space, addr, len, a.side_effects) }
	end

	handlers.write = function (a)
		local tag = a.cpu or ":maincpu"
		local space = a.space or "p"
		local addr = tonumber(a.addr) or 0
		local n = write_bytes(tag, space, addr, a.data or "", a.side_effects)
		return { addr = addr, written = n }
	end

	-- dasm writes to a file; the caller reads it back off disk rather than
	-- dragging potentially huge listings through this socket.
	handlers.disasm = function (a)
		local file = a.file or error("disasm requires a file path", 0)
		local addr = tonumber(a.addr) or 0
		local len = tonumber(a.len) or 64
		-- Numbers in debugger commands are parsed as expressions, whose default
		-- base is HEX. Formatting an address with %d silently relocates it
		-- (byte 32026 becomes 0x32026), so every number here must be %X.
		local cmd = string.format("dasm %s,%X,%X,%d", file, addr, len, a.opcodes and 1 or 0)
		if a.cpu then cmd = cmd .. "," .. a.cpu end
		return { output = run_command(cmd), file = file }
	end

	handlers.expr = function (a)
		local dbg = require_debugger()
		local expression = a.expression or error("expr requires an expression", 0)
		local tag = a.cpu or (dbg.visible_cpu and dbg.visible_cpu.tag) or ":maincpu"
		-- extra parens: cpu_device returns two values, and the two-argument
		-- symbol_table factory means an unwrapped call would bind the wrong one
		local st = emu.symbol_table((cpu_device(tag)))
		local parsed = emu.parsed_expression(st, expression, a.base and tonumber(a.base) or 16)
		return { expression = expression, value = parsed:execute() }
	end

	handlers.command = function (a)
		return { output = run_command(a.text or error("command requires text", 0)) }
	end

	handlers.console = function (a)
		local lines, seq = console_lines(a.since and tonumber(a.since) or nil)
		return { lines = lines, seq = seq }
	end

	----------------------------------------------------------------------
	-- execution control (schedules only; poll `status` for the result)
	----------------------------------------------------------------------

	handlers.stop = function ()
		require_debugger().execution_state = "stop"
		return { state = "stop" }
	end

	handlers.run = function (a)
		local dbg = require_debugger()
		if a and a.addr then
			run_command(string.format("go %X", tonumber(a.addr)))  -- hex: see disasm
		else
			dbg.execution_state = "run"
		end
		return { scheduled = "run" }
	end

	handlers.step = function (a)
		local dbg = cpu_debug(a and a.cpu)
		dbg:step((a and tonumber(a.count)) or 1)
		return { scheduled = "step" }
	end

	-- device_debug's Lua binding exposes only step/go, so over/out go through
	-- the console command path.
	handlers.over = function (a)
		run_command(string.format("over %X", (a and tonumber(a.count)) or 1))  -- hex: see disasm
		return { scheduled = "over" }
	end

	handlers.out = function ()
		run_command("out")
		return { scheduled = "out" }
	end

	----------------------------------------------------------------------
	-- breakpoints and watchpoints
	----------------------------------------------------------------------

	-- NEVER pass nil for condition/action. Both Lua bindings declare them as
	-- `char const *`, but debug_breakpoint/debug_watchpoint take `action` as a
	-- std::string_view -- constructing one from a null pointer is undefined
	-- behaviour and takes MAME down. `condition` happens to be null-guarded
	-- (points.cpp uses `condition ? condition : "1"`), but we pass MAME's own
	-- default explicitly rather than depend on that.
	local function point_strings(a)
		return a.condition or "1", a.action or ""
	end

	handlers.bpset = function (a)
		local dbg = cpu_debug(a.cpu)
		local addr = tonumber(a.addr) or error("bpset requires an addr", 0)
		local cond, action = point_strings(a)
		local idx = dbg:bpset(addr, cond, action)
		return { index = idx, addr = addr }
	end

	handlers.bpclear = function (a)
		local dbg = cpu_debug(a.cpu)
		if a.index then
			return { cleared = dbg:bpclear(tonumber(a.index)) }
		end
		dbg:bpclear()
		return { cleared = "all" }
	end

	handlers.bplist = function (a)
		local dbg = cpu_debug(a and a.cpu)
		local out = {}
		for idx, bp in pairs(dbg:bplist()) do
			out[#out + 1] = {
				index = idx, addr = bp.address, enabled = bp.enabled,
				condition = bp.condition, action = bp.action }
		end
		return { breakpoints = out }
	end

	handlers.wpset = function (a)
		local dbg, dev = cpu_debug(a.cpu)
		local space = dev.spaces[a.space or "program"]
		if not space then error("no such address space: " .. tostring(a.space), 0) end
		local addr = tonumber(a.addr) or error("wpset requires an addr", 0)
		local len = tonumber(a.len) or 1
		local cond, action = point_strings(a)
		local idx = dbg:wpset(space, a.type or "w", addr, len, cond, action)
		return { index = idx, addr = addr, len = len, type = a.type or "w" }
	end

	handlers.wpclear = function (a)
		local dbg = cpu_debug(a.cpu)
		if a.index then
			return { cleared = dbg:wpclear(tonumber(a.index)) }
		end
		dbg:wpclear()
		return { cleared = "all" }
	end

	-- wplist is per-address-space: its binding is (device_debug, addr_space),
	-- unlike bplist which takes the device alone.
	handlers.wplist = function (a)
		a = a or {}
		local dbg, dev = cpu_debug(a.cpu)
		local space = dev.spaces[a.space or "program"]
		if not space then error("no such address space: " .. tostring(a.space), 0) end
		local out = {}
		for idx, wp in pairs(dbg:wplist(space)) do
			out[#out + 1] = {
				index = idx, addr = wp.address, len = wp.length,
				type = wp.type, enabled = wp.enabled,
				condition = wp.condition, action = wp.action }
		end
		return { watchpoints = out }
	end

	----------------------------------------------------------------------
	-- inputs -- lets an agent press the synth's front panel and watch what
	-- the firmware does in response
	----------------------------------------------------------------------

	handlers.inputs = function ()
		local out = {}
		for ptag, port in pairs(manager.machine.ioport.ports) do
			local fields = {}
			for fname, field in pairs(port.fields) do
				fields[#fields + 1] = { name = fname, mask = field.mask, maxvalue = field.maxvalue }
			end
			out[#out + 1] = { port = ptag, fields = fields }
		end
		return { ports = out }
	end

	local function find_field(ptag, fname)
		local port = manager.machine.ioport.ports[ptag]
		if not port then error("no such ioport: " .. tostring(ptag), 0) end
		local field = port.fields[fname]
		if not field then error("no such field: " .. tostring(fname), 0) end
		return field
	end

	handlers.input_set = function (a)
		local field = find_field(a.port, a.field)
		field:set_value(tonumber(a.value) or 1)
		return { port = a.port, field = a.field, value = a.value }
	end

	handlers.input_clear = function (a)
		find_field(a.port, a.field):clear_value()
		return { port = a.port, field = a.field, cleared = true }
	end

	----------------------------------------------------------------------
	-- image devices -- how external data gets into the machine. For a synth
	-- that means MIDI, a far richer stimulus channel than button presses.
	----------------------------------------------------------------------

	handlers.images = function ()
		local out = {}
		for tag, img in pairs(manager.machine.images) do
			out[#out + 1] = {
				tag = tag,
				instance = img.instance_name,
				type = img.image_type_name,
				loaded = img.exists,
				filename = img.exists and img.filename or nil,
				reset_on_load = img.is_reset_on_load }
		end
		return { images = out }
	end

	local function find_image(tag)
		if not tag then error("image commands require a device tag", 0) end
		local img = manager.machine.images[tag]
		if not img then error("no such image device: " .. tostring(tag), 0) end
		return img
	end

	handlers.image_load = function (a)
		local img = find_image(a.device)
		-- load() returns nil on success, or a message describing the failure
		local err = img:load(a.file or error("image_load requires a file", 0))
		if err then error("load failed: " .. tostring(err), 0) end
		return { device = a.device, file = a.file, loaded = true }
	end

	handlers.image_unload = function (a)
		find_image(a.device):unload()
		return { device = a.device, unloaded = true }
	end

	----------------------------------------------------------------------
	-- save states -- snapshot before an experiment, restore to repeat it
	----------------------------------------------------------------------

	-- Both of these map to running_machine::schedule_save/load, so they take
	-- effect at the next scheduling point rather than immediately. Let the
	-- machine run at least one frame before assuming the state has changed.
	handlers.state_save = function (a)
		manager.machine:save(a.file or error("state_save requires a file", 0))
		return { scheduled = "save", file = a.file }
	end

	handlers.state_load = function (a)
		manager.machine:load(a.file or error("state_load requires a file", 0))
		return { scheduled = "load", file = a.file }
	end

	----------------------------------------------------------------------
	-- dispatch
	----------------------------------------------------------------------

	local function dispatch(line)
		local decoded = json.parse(line)
		if type(decoded) ~= "table" then
			reply(nil, false, "malformed request")
			return
		end
		local id = decoded.id
		local handler = handlers[decoded.cmd]
		if not handler then
			reply(id, false, "unknown command: " .. tostring(decoded.cmd))
			return
		end
		-- A bad request must never take the emulator down with it.
		local ok, result = pcall(handler, decoded.args or {})
		reply(id, ok, result)
	end

	local function pump()
		if not sock then return end

		-- Drain whatever the non-blocking socket has for us. A read returning
		-- zero bytes means either "nothing pending" or "peer hung up" -- the
		-- two are indistinguishable at this level.
		local got = 0
		while true do
			local ok, chunk = pcall(function () return sock:read(RX_CHUNK) end)
			if not ok or not chunk or #chunk == 0 then break end
			rxbuf = rxbuf .. chunk
			got = got + #chunk
		end

		if got > 0 then
			have_client = true
			last_activity = now_seconds()
		elseif have_client and (now_seconds() - last_activity) > IDLE_TIMEOUT then
			-- The listening socket is closed once a connection is accepted, so
			-- a departed client would otherwise lock out every future one. We
			-- recycle on silence rather than probing with a write: MAME installs
			-- no SIGPIPE handler, so writing to a hung-up peer can take the
			-- whole emulator down. A client that was merely idle just gets a
			-- dropped connection and reconnects.
			emu.print_verbose("agentbridge: client idle, reopening listener")
			relisten()
			return
		end

		while true do
			local nl = rxbuf:find("\n", 1, true)
			if not nl then break end
			local line = rxbuf:sub(1, nl - 1):gsub("\r$", "")
			rxbuf = rxbuf:sub(nl + 1)
			if #line > 0 then
				local ok, err = pcall(dispatch, line)
				if not ok then
					emu.print_error("agentbridge: dispatch failed: " .. tostring(err))
				end
			end
		end
	end

	----------------------------------------------------------------------
	-- lifecycle
	----------------------------------------------------------------------

	reset_subscription = emu.add_machine_reset_notifier(function ()
		debugger = manager.machine.debugger
		if not debugger then
			emu.print_error("agentbridge: debugger not enabled -- start MAME with -debug")
			return
		end
		symbols = emu.symbol_table(manager.machine)
		console_seq = 0
		emu.print_info(string.format("agentbridge: listening on 127.0.0.1:%d", port))
	end)

	stop_subscription = emu.add_machine_stop_notifier(function ()
		debugger = nil
		symbols = nil
	end)

	listen()

	emu.register_periodic(function ()
		if not sock then return end
		local ok, err = pcall(pump)
		if not ok then
			emu.print_error("agentbridge: pump failed: " .. tostring(err))
		end
	end)
end

return exports
