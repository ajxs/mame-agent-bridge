---
name: mame-re
description: Drive MAME's debugger autonomously through the agentbridge plugin to reverse-engineer firmware running on any emulated machine - inspect and diff memory, locate variables, find and disassemble the code that writes them, set breakpoints and watchpoints, and operate the machine's controls. Use whenever investigating how emulated firmware behaves, stepping through code in MAME, or correlating a running machine against a disassembly.
---

# Driving MAME's debugger

Everything goes through one script:

```
python3 ~/.claude/skills/mame-re/mamectl.py <command>
```

It manages its own connection: it starts a background relay on first use,
holds the link open, reconnects if MAME restarts, and keepalives so the
plugin's idle timer never drops it. **You do not need to set any of that up.**

If an equivalent MCP tool (`mame_*`) is registered, it does the same thing;
the script is the always-available path and the one that recovers from
connection problems.

**All addresses and lengths are hex.**

## Load symbols if a disassembly exists

If the project has a disassembly, point the tool at it and every address comes
back named — `8654 <voice_data+0x14>` rather than `8654` — with labels printed
in disassembly and call targets resolved. This is the single biggest
difference in how readable the results are, so do it first.

```
export MAME_SYMBOLS=/path/to/listing.lst      # or --symbols FILE
```

Parsing is assembler-agnostic, with the format detected automatically:

| Format | Source |
| --- | --- |
| `asl-symtab` | The Symbol Table an `asl -L` listing ends with — preferred |
| `asl-listing` | The listing body, if the symbol table was suppressed |
| `generic` | `ADDR name`, `name ADDR`, or `name EQU 1234h` |

Any assembler that can emit a symbol file works through the generic handler;
one whose format needs special handling gets its own entry in
`Symbols._formats()`. The loader prints which format it used, so an unexpected
answer there is the first thing to check when names look wrong.

Two things follow from symbol files containing constants as well as addresses:
a value below `0x100` is reported as a number rather than named, and where a
constant and a code symbol share an address the code symbol wins.

## Always start with `discover`

```
mamectl.py discover
```

Reports the CPU and its address spaces, the memory regions, the **full memory
map read out of the machine itself**, and every input port and field.

Never assume a memory map, register set, CPU or button layout from the machine's
name — ask for it. `discover` output is the ground truth for which ranges are
RAM, which are ROM, and which are peripherals.

## The three workhorse commands

**Locate a variable** — which byte holds a parameter:

```
mamectl.py probe <addr> <len> --press :PORT:FIELD [--dwell 1.0]
```

Takes three snapshots: baseline, a control run touching nothing, then the same
run with the stimulus. Reports only bytes that changed under the stimulus **and
not** in the control, with the changed bit numbers. The control pass is what
makes the result usable — a raw before/after diff is mostly counters and
scratch. It also flags evenly-spaced hits as a likely array of structures.

**Find the code responsible** — what writes that byte:

```
mamectl.py writer <addr> --press :PORT:FIELD
```

Watchpoints the address, applies the stimulus, and on the halt reports the
writing instruction's PC, the registers at that moment, and a correctly
aligned disassembly around it. Run this on any address `probe` turns up:
the register dump is what converts "address X changed" into "array at base B,
stride S, field at offset O", which a diff alone can never tell you.

**Find code from behaviour** — when you have no address to watch yet:

```
mamectl.py codediff --press :PORT:FIELD [--dwell 1.0]
```

Traces a control run and a stimulus run and subtracts them, reporting the
address ranges reached only under the stimulus. Where `writer` needs an address
to start from, this needs only an observable behaviour, so it is the right
entry point into an unfamiliar machine. With symbols loaded it names the whole
handling chain directly.

## Other commands

```
status | regs | read <addr> [len] | write <addr> <hex>
dasm <addr> [len]            alignment-synchronised disassembly
step|over|out [count] | run [--addr A] [--no-wait] | stop
bp set|clear|list <addr>     breakpoints
wp set|clear|list <addr> [len] [--type r|w|rw]
inputs [filter] | press :PORT:FIELD
eval <expr> | cmd <raw debugger command> | console
backtrace [--depth N]        heuristic call chain from the stack at a halt
array <base> <stride> <count>  dump an array of structs, marking fields that vary
images | midi <hex...> [--note N]   see below
```

**`backtrace`** answers "who called this" at a halt. It has no frame pointer to
work from, so it tests each stacked value for being preceded by something that
decodes as a call. Neighbouring byte offsets can both match: trust the chain at
a consistent stride, and prefer frames whose call target lands in the routine
of the frame below.

**`array`** is the natural follow-on when `probe` reports an even stride — it
prints the entries as a grid and marks the columns that differ, turning "there
is a structure here" into a field layout.

## Stimulus: controls or MIDI

`probe`, `writer` and `codediff` all accept either trigger:

```
--press :PORT:FIELD           a front panel control
--midi "90 3C 64" "80 3C 00"  raw MIDI messages
```

**Prefer MIDI where the machine has an input for it.** It reaches far more
behaviour than the front panel — notes, controllers, program changes and SysEx
exercise paths no button can, and it needs no knowledge of the panel layout.
`mamectl.py midi ...` sends messages standalone; `images` lists the devices.

Two caveats: playback is scheduled by the device rather than instant and never
begins before 10 seconds of machine time, so a freshly booted machine will not
react; and a `midiout` image, where present, can capture what the machine
transmits in reply.

## Operating autonomously

**Read-only work needs no permission** — `discover`, `read`, `dasm`, `regs`,
`status`, breakpoints, watchpoints, stepping. Just do it and report findings.

**MAME is started by the human**, with both flags:
`mame <system> -debug -plugin agentbridge`. `-debug` alone leaves the plugin
inactive; without the plugin nothing listens. If the script reports
`MAME UNREACHABLE`, say so once with that command and stop — do not retry in a
loop, and do not try to launch MAME yourself.

**Clear stale breakpoints and watchpoints before any experiment.** MAME
persists them per machine across runs, including from a crashed session, so a
leftover point will halt you somewhere baffling. `bp clear` and `wp clear`.

**Pressing controls can permanently modify the machine's NVRAM** — patch data,
settings, calibration. `probe`, `writer` and `codediff` all press buttons. Pass
**`--snapshot`** to bracket the experiment in a save state and restore it
afterwards, which makes it both non-destructive and repeatable. Use it on any
machine whose stored state matters. Say what you are about to change before
writing memory or loading a state.

**Heed the plugin version warning.** If the client reports a version mismatch,
MAME is running an older copy of `init.lua` than the client expects and may
behave differently from what the tools assume. Ask for a restart rather than
working around it.

**Halt before snapshotting memory.** A running machine mutates RAM mid-read, so
a "snapshot" taken while running is smeared across time. `probe` handles this
itself.

## Correctness rules the tooling can't enforce

**Reads are side-effect-free by default — keep them that way.** Most of the
upper address space is usually peripherals: a live read of a status register
can clear an interrupt latch, pop a FIFO or acknowledge an event, destroying
the state being observed. Only allow side effects to deliberately watch
hardware react. Check `discover`'s map to see which ranges are device handlers.

**Numbers in raw `cmd` text are expressions with a hex default base.** The
other subcommands handle this; `cmd` passes your text through verbatim, so
`dasm f,32026,40` disassembles `0x32026`.

**Never disassemble from an arbitrary offset.** On a variable-length ISA,
starting mid-instruction desynchronises the stream and yields plausible
nonsense — `illegal` opcodes and absurd operands are the tell. `dasm` and
`writer` sync onto a known-good boundary automatically; if you drop to raw
`cmd`, you lose that.

**Confirm skip semantics before trusting control flow.** Several 8-bit families
use instructions that *skip* the following instruction rather than branching.
Misreading one inverts the logic of every branch annotated after it.

**Execution control is asynchronous** — resuming only schedules the resume.
The subcommands poll for the halt; raw calls must too.

## Reporting

Separate **observed** from **inferred**. "Bit 4 is set in 8 entries spaced
0x28 apart" is observed; "this is the portamento enable flag" is inferred from
a button label. State which is which and what would confirm it — a matching
MIDI controller number, a datasheet field, agreement with an existing
disassembly.

Record target-specific findings — memory maps, structure offsets, routine
addresses — in the project's own notes or disassembly, never in this file.

Execution traces reach millions of lines in seconds; write them to a file and
grep it rather than reading one into the conversation.
