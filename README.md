# MAME Agent Bridge

Allows an AI Agent to externally instrument MAME's debugger. This lets an agent single-step firmware, inspect memory, and interact with visual elements within the emulated device interface.

No changes to MAME itself are needed:

| Piece | Runs | Job |
| --- | --- | --- |
| `init.lua` | Inside MAME, as a plugin | Serves a line-delimited JSON protocol over TCP |
| `mcp/mame_mcp.py` | Alongside Claude Code | Translates MCP tool calls into that protocol |
| `skill/mamectl.py` | Anywhere | Command-line client; manages its own connection |
| `skill/SKILL.md` | Claude Code | Teaches an agent how to drive all of the above |

The MCP server and the CLI are alternatives — use either. The CLI needs no
registration and starts its own relay, so it also works as the recovery path
when a connection misbehaves.

## Quick start

```sh
make install MAME=/path/to/mame     # symlinks the plugin and the skill
mame <system> -debug -plugin agentbridge
skill/mamectl.py discover
```

`make test` runs both suites; `make check` confirms MAME discovers the plugin.

## Setup

**1. Install the plugin into MAME.** This repo *is* the plugin directory, so copy or symlink it into MAME's `plugins/` under the name `agentbridge` (the name must match the `name` field in `plugin.json`):

```sh
ln -s /path/to/mame-agentbridge /path/to/mame/plugins/agentbridge
```

**2. Build MAME with debugger support** (the default build has it).

**3. Start MAME with the debugger and the plugin:**

```sh
mame <system> -debug -plugin agentbridge
```

You should see `agentbridge: listening on 127.0.0.1:8123` in the log.
Override the port with `MAME_AGENTBRIDGE_PORT` if 8123 is taken.

**4. Register the MCP server with Claude Code:**

```sh
claude mcp add mame -- python3 /path/to/mame-agentbridge/mcp/mame_mcp.py
```

or drop this in `.mcp.json` at your project root:

```json
{
  "mcpServers": {
    "mame": {
      "command": "python3",
      "args": ["/path/to/mame-agentbridge/mcp/mame_mcp.py"]
    }
  }
}
```

## Tools

**Orientation:** `mame_status`, `mame_cpus`, `mame_regions`, `mame_registers`

**Memory:** `mame_read_memory`, `mame_write_memory`, `mame_disassemble`, `mame_eval`

**Execution:** `mame_step`, `mame_step_over`, `mame_step_out`, `mame_run`, `mame_stop`

**Breakpoints:** `mame_break_set` / `_clear` / `_list`, `mame_watch_set` / `_clear` / `_list`

**The machine:** `mame_inputs`, `mame_press`, `mame_release`, `mame_save_state`,
`mame_load_state`, `mame_trace_start`, `mame_trace_stop`

**Escape hatch:** `mame_command` runs any raw debugger console command,
`mame_console` reads the log.

## What the CLI adds

`skill/mamectl.py` wraps the same protocol but packages the investigative
workflows as single commands:

| Command | Does |
| --- | --- |
| `discover` | CPU, spaces, regions, **memory map read from the machine**, inputs |
| `probe` | Controlled diff to locate a variable, filtering out natural churn |
| `writer` | Watchpoint an address, then report the writing PC, registers and aligned disassembly |
| `codediff` | Subtract a control trace from a stimulus trace to find code from *behaviour* |
| `backtrace` | Heuristic call chain from the stack at a halt |
| `array` | Dump an array of structures, marking the fields that vary |
| `midi` | Send MIDI in, via the machine's `midiin` image device |

`probe`, `writer` and `codediff` take either `--press :PORT:FIELD` or `--midi "90 3C 64"` as their stimulus. MIDI reaches far more of a machine's behaviour than its front panel, and needs no knowledge of the panel layout.

Point it at a disassembly listing (`--symbols`, or `$MAME_SYMBOLS`) and every address is reported by name, with call targets resolved. Symbol parsing is assembler-agnostic — an `asl` symbol table, an `asl` listing body, or a plain `ADDR name` / `name EQU 1234h` file, detected automatically. Supporting another assembler's symbol output means adding one handler to `Symbols._formats()`; `test/test_symbols.py` is the contract it must satisfy.

`--snapshot` brackets an experiment in a save state, so pressing controls cannot permanently alter NVRAM.

## Notes for 8-bit targets

**Reads don't trigger hardware behaviour.** `mame_read_memory` goes through the debugger's own read path with side-effects suppressed. So reading a memory-mapped peripheral register won't alter its state, such as clearing flags, or popping a FIFO.

**Bank switching.** `space: "m"` reads a memory *region* (the raw ROM image) so you can read any part of the firmware regardless of which bank the CPU currently sees. Use `mame_regions` to list them, then pass the region tag as `cpu`. The other spaces are `p` program (default), `d` data, `i` I/O, and `o` opcode/direct.

**Watchpoints find the code that touches a variable.** Once you've spotted a byte of RAM that changes when you turn a knob, `mame_watch_set` on it will halt at whatever wrote it.

## Caveats

**A disconnecting client can, in principle, kill MAME.** MAME doesn't install a `SIGPIPE` handler, and `posixsocket.cpp` writes with plain `::write()`. If the MCP server dies between sending a request and reading the reply, MAME's reply write can raise `SIGPIPE` and terminate the emulator. The plugin avoids making this worse, it detects a departed client by silence rather than by probing with a write, but the reply path is still exposed. If you hit it, a one-line `signal(SIGPIPE, SIG_IGN)` in MAME's startup removes the risk entirely.

**Only one client at a time.** MAME's socket layer closes the listening socket once a connection is accepted, so a client that disconnects would otherwise lock out every future one. The plugin reopens the listener after `IDLE_TIMEOUT` (15s) of silence; a client that was merely idle gets dropped and reconnects on its next request. Note that Lua cannot detect the disconnect directly — `emu_file::read` discards the error condition, so EOF and "no data" are indistinguishable — and probing with a write risks the `SIGPIPE` above, which is why silence is the trigger.

**Save/load are scheduled, not immediate.** They map to `running_machine::schedule_save/load`, which take effect at the next scheduling point. Let the machine run a frame before assuming the state changed.

**Traces get huge.** `mame_trace_start` can produce millions of lines in seconds. Grep the file rather than reading it whole.

## Protocol

One JSON object per line, both directions:

```
-->  {"id":1,"cmd":"read","args":{"addr":49152,"len":16}}
<--  {"id":1,"ok":true,"result":{"addr":49152,"data":"c9..."}}
<--  {"id":1,"ok":false,"error":"no such device: :nope"}
```

Adding a command means adding one function to the `handlers` table in `init.lua` and one entry to `TOOLS` in `mame_mcp.py`.

One trap when extending: MAME's bundled JSON library is dkjson, whose `isarray()` treats a numeric `n` key as an array-length marker — a table `{n = 3}` encodes as `[null,null,null]`, not `{"n":3}`. Never use a bare `n` key in a reply.

## License

Copyright (C) 2026 ajxs.

Licensed under the GNU General Public License, version 3 or later
(`GPL-3.0-or-later`). See [LICENSE](LICENSE) for the full text.

This is a standalone plugin loaded by MAME at runtime; it is not derived from,
and does not modify, MAME itself (which is BSD-3-Clause).
