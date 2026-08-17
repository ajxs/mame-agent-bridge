#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# copyright-holders: ajxs
"""MCP server exposing MAME's debugger, via the `agentbridge` Lua plugin.

Talks MCP (JSON-RPC 2.0 over stdio) to the client, and line-delimited JSON over
TCP to the plugin running inside MAME. Deliberately dependency-free so it runs
under a stock system Python with no venv.

Usage:
    mame_mcp.py [--host 127.0.0.1] [--port 8123]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import time
from typing import Any, Callable

# ---------------------------------------------------------------------------
# bridge client
# ---------------------------------------------------------------------------

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8123

# The plugin is pumped from MAME's periodic callback: ~60Hz while running,
# ~20Hz while halted in the debugger's wait loop. A few seconds is generous.
REQUEST_TIMEOUT = 10.0
POLL_INTERVAL = 0.02


class BridgeError(RuntimeError):
    pass


class Bridge:
    """Synchronous request/response client for the agentbridge socket."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._sock: socket.socket | None = None
        self._buf = b""
        self._next_id = 1

    def _connect(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        try:
            sock = socket.create_connection((self.host, self.port), timeout=REQUEST_TIMEOUT)
        except OSError as exc:
            raise BridgeError(
                f"cannot reach MAME on {self.host}:{self.port} ({exc}). "
                "Is MAME running with -debug -plugin agentbridge?"
            ) from exc
        sock.settimeout(REQUEST_TIMEOUT)
        self._sock = sock
        self._buf = b""
        return sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._buf = b""

    def call(self, cmd: str, **args: Any) -> dict[str, Any]:
        # The plugin drops an idle connection after ~15s and reopens its
        # listener; MAME's socket layer only allows one client per listener, so
        # reconnecting is the normal path, not an error case. Retry a few times
        # with a short backoff to cover the moment the listener is being
        # recycled.
        last: Exception | None = None
        for attempt in range(3):
            try:
                return self._call_once(cmd, args)
            except (BridgeError, OSError) as exc:
                last = exc
                self.close()
                if attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
        assert last is not None
        raise last

    def _call_once(self, cmd: str, args: dict[str, Any]) -> dict[str, Any]:
        sock = self._connect()
        req_id = self._next_id
        self._next_id += 1
        payload = json.dumps({"id": req_id, "cmd": cmd, "args": args}) + "\n"
        try:
            sock.sendall(payload.encode("utf-8"))
        except OSError as exc:
            raise BridgeError(f"send failed: {exc}") from exc

        deadline = time.monotonic() + REQUEST_TIMEOUT
        while True:
            nl = self._buf.find(b"\n")
            if nl >= 0:
                line = self._buf[:nl]
                self._buf = self._buf[nl + 1 :]
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except ValueError as exc:
                    raise BridgeError(f"malformed reply: {line!r} ({exc})") from exc
                # Ignore stale replies from a timed-out earlier request.
                if msg.get("id") != req_id:
                    continue
                if not msg.get("ok"):
                    raise BridgeError(str(msg.get("error", "unknown error")))
                return msg.get("result") or {}

            if time.monotonic() > deadline:
                raise BridgeError(
                    f"timed out waiting for reply to '{cmd}'. MAME may be paused "
                    "in a way that stops its periodic callback from running."
                )
            try:
                chunk = sock.recv(65536)
            except socket.timeout as exc:
                raise BridgeError(f"timed out reading reply to '{cmd}'") from exc
            except OSError as exc:
                raise BridgeError(f"recv failed: {exc}") from exc
            if not chunk:
                raise BridgeError("MAME closed the connection")
            self._buf += chunk


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def parse_addr(value: Any) -> int:
    """Accept 0xC000, $C000, C000h, 49152, or a plain int."""
    if isinstance(value, bool):
        raise ValueError("address must be a number, not a boolean")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip().lower().replace("_", "")
        if not text:
            raise ValueError("empty address")
        try:
            if text.startswith("0x"):
                return int(text[2:], 16)
            if text.startswith("$"):
                return int(text[1:], 16)
            if text.endswith("h"):
                return int(text[:-1], 16)
            return int(text, 10)
        except ValueError:
            # Bare hex like "c000" is the common case in disassembly listings.
            try:
                return int(text, 16)
            except ValueError as exc:
                raise ValueError(f"cannot parse address {value!r}") from exc
    raise ValueError(f"cannot parse address {value!r}")


def hexdump(data: str, base: int) -> str:
    """Render the plugin's hex string as an address/hex/ASCII dump."""
    try:
        raw = bytes.fromhex(data)
    except ValueError:
        return data
    lines = []
    for offset in range(0, len(raw), 16):
        row = raw[offset : offset + 16]
        hex_part = " ".join(f"{b:02x}" for b in row)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"{base + offset:06X}  {hex_part:<47}  {ascii_part}")
    return "\n".join(lines)


def read_output_file(path: str, max_lines: int = 400) -> str:
    """Read a file MAME wrote, truncating so huge listings can't flood context."""
    try:
        with open(path, "r", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        return f"(could not read {path}: {exc})"
    if len(lines) > max_lines:
        kept = lines[:max_lines]
        kept.append(
            f"... truncated: {len(lines)} lines total, showing first {max_lines}. "
            f"Full output is at {path}"
        )
        return "\n".join(kept)
    return "\n".join(lines)


def temp_path(suffix: str) -> str:
    handle, path = tempfile.mkstemp(prefix="mame_agentbridge_", suffix=suffix)
    os.close(handle)
    return path


# ---------------------------------------------------------------------------
# tool implementations
# ---------------------------------------------------------------------------

BRIDGE: Bridge


def fmt_status(status: dict[str, Any]) -> str:
    state = status.get("state", "?")
    parts = [f"state={state}"]
    if status.get("cpu"):
        parts.append(f"cpu={status['cpu']}")
    if status.get("pc") is not None:
        parts.append(f"pc=0x{int(status['pc']):X}")
    return " ".join(parts)


def wait_for_halt(timeout: float) -> dict[str, Any]:
    """Poll until the machine halts, or the timeout expires.

    Execution control commands only *schedule* a resume: the machine does not
    move until the plugin's callback returns and MAME's wait loop re-evaluates.
    So every stepping tool has to poll rather than expect a synchronous answer.
    """
    deadline = time.monotonic() + timeout
    while True:
        status = BRIDGE.call("status")
        if status.get("state") == "stop":
            return status
        if time.monotonic() > deadline:
            status["timed_out"] = True
            return status
        time.sleep(POLL_INTERVAL)


def describe_halt(status: dict[str, Any], console_since: int | None = None) -> str:
    if status.get("timed_out"):
        head = f"Still running after timeout ({fmt_status(status)})"
    else:
        head = f"Halted: {fmt_status(status)}"
    try:
        console = BRIDGE.call("console", since=console_since) if console_since is not None else None
    except BridgeError:
        console = None
    if console and console.get("lines"):
        tail = "\n".join(console["lines"][-10:])
        return f"{head}\n\n{tail}"
    return head


def tool_status(_: dict[str, Any]) -> str:
    return fmt_status(BRIDGE.call("status"))


def tool_cpus(_: dict[str, Any]) -> str:
    result = BRIDGE.call("cpus")
    rows = result.get("cpus") or []
    if not rows:
        return "No debuggable CPUs found."
    return "\n".join(
        f"{c['tag']}  ({c.get('name','?')})  spaces: {', '.join(c.get('spaces') or [])}"
        for c in rows
    )


def tool_regions(_: dict[str, Any]) -> str:
    result = BRIDGE.call("regions")
    rows = result.get("regions") or []
    if not rows:
        return "No memory regions found."
    out = ["Memory regions (raw backing images -- readable with space='m'):"]
    for r in rows:
        out.append(
            f"  {r['tag']}  size={r.get('size')} bytes  "
            f"bitwidth={r.get('bitwidth')}  {r.get('endianness','')}"
        )
    return "\n".join(out)


def tool_registers(args: dict[str, Any]) -> str:
    result = BRIDGE.call("registers", cpu=args.get("cpu"))
    regs = result.get("registers") or []
    if not regs:
        return "No registers exposed."
    parts = []
    for r in regs:
        value = r.get("value")
        parts.append(f"{r['name']}={value:X}" if isinstance(value, int) else f"{r['name']}={value}")
    return f"{result.get('cpu','?')}: " + "  ".join(parts)


def tool_read_memory(args: dict[str, Any]) -> str:
    addr = parse_addr(args["addr"])
    length = int(args.get("len", 64))
    result = BRIDGE.call(
        "read",
        addr=addr,
        len=length,
        space=args.get("space", "p"),
        cpu=args.get("cpu"),
        side_effects=bool(args.get("side_effects", False)),
    )
    return hexdump(result.get("data", ""), result.get("addr", addr))


def tool_write_memory(args: dict[str, Any]) -> str:
    addr = parse_addr(args["addr"])
    data = str(args["data"]).replace(" ", "").replace("0x", "")
    result = BRIDGE.call(
        "write",
        addr=addr,
        data=data,
        space=args.get("space", "p"),
        cpu=args.get("cpu"),
        side_effects=bool(args.get("side_effects", False)),
    )
    return f"Wrote {result.get('written', 0)} byte(s) at 0x{addr:X}."


def tool_disassemble(args: dict[str, Any]) -> str:
    addr = parse_addr(args["addr"])
    length = int(args.get("len", 64))
    path = temp_path(".asm")
    try:
        BRIDGE.call(
            "disasm",
            addr=addr,
            len=length,
            file=path,
            cpu=args.get("cpu"),
            opcodes=bool(args.get("opcodes", True)),
        )
        # MAME writes the listing synchronously while we're inside its callback,
        # so it is on disk by the time the reply comes back.
        return read_output_file(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def tool_eval(args: dict[str, Any]) -> str:
    result = BRIDGE.call("expr", expression=args["expression"], cpu=args.get("cpu"))
    value = result.get("value")
    if isinstance(value, int):
        return f"{result.get('expression')} = {value} (0x{value:X})"
    return f"{result.get('expression')} = {value}"


def tool_command(args: dict[str, Any]) -> str:
    result = BRIDGE.call("command", text=args["text"])
    lines = result.get("output") or []
    return "\n".join(lines) if lines else "(no output)"


def tool_console(args: dict[str, Any]) -> str:
    result = BRIDGE.call("console", since=args.get("since"))
    lines = result.get("lines") or []
    return "\n".join(lines) if lines else "(no new console output)"


def _control(cmd: str, args: dict[str, Any], **extra: Any) -> str:
    try:
        seq = BRIDGE.call("console").get("seq")
    except BridgeError:
        seq = None
    BRIDGE.call(cmd, **extra)
    status = wait_for_halt(float(args.get("timeout", 5.0)))
    return describe_halt(status, seq)


def tool_step(args: dict[str, Any]) -> str:
    return _control("step", args, count=int(args.get("count", 1)), cpu=args.get("cpu"))


def tool_step_over(args: dict[str, Any]) -> str:
    return _control("over", args, count=int(args.get("count", 1)))


def tool_step_out(args: dict[str, Any]) -> str:
    return _control("out", args)


def tool_run(args: dict[str, Any]) -> str:
    extra: dict[str, Any] = {}
    if args.get("addr") is not None:
        extra["addr"] = parse_addr(args["addr"])
    if not args.get("wait", True):
        BRIDGE.call("run", **extra)
        return "Resumed. Not waiting for a halt."
    return _control("run", args, **extra)


def tool_stop(_: dict[str, Any]) -> str:
    BRIDGE.call("stop")
    return fmt_status(wait_for_halt(2.0))


def tool_break_set(args: dict[str, Any]) -> str:
    result = BRIDGE.call(
        "bpset",
        addr=parse_addr(args["addr"]),
        condition=args.get("condition"),
        action=args.get("action"),
        cpu=args.get("cpu"),
    )
    return f"Breakpoint {result.get('index')} set at 0x{int(result.get('addr', 0)):X}."


def tool_break_clear(args: dict[str, Any]) -> str:
    result = BRIDGE.call("bpclear", index=args.get("index"), cpu=args.get("cpu"))
    return f"Cleared breakpoint(s): {result.get('cleared')}"


def tool_break_list(args: dict[str, Any]) -> str:
    rows = BRIDGE.call("bplist", cpu=args.get("cpu")).get("breakpoints") or []
    if not rows:
        return "No breakpoints set."
    out = []
    for b in rows:
        line = f"#{b['index']}  0x{int(b['addr']):X}  {'enabled' if b.get('enabled') else 'disabled'}"
        if b.get("condition"):
            line += f"  if {b['condition']}"
        if b.get("action"):
            line += f"  do {b['action']}"
        out.append(line)
    return "\n".join(out)


def tool_watch_set(args: dict[str, Any]) -> str:
    result = BRIDGE.call(
        "wpset",
        addr=parse_addr(args["addr"]),
        len=int(args.get("len", 1)),
        type=args.get("type", "w"),
        space=args.get("space", "program"),
        condition=args.get("condition"),
        action=args.get("action"),
        cpu=args.get("cpu"),
    )
    return (
        f"Watchpoint {result.get('index')} set at 0x{int(result.get('addr', 0)):X} "
        f"({result.get('len')} byte(s), type={result.get('type')})."
    )


def tool_watch_clear(args: dict[str, Any]) -> str:
    result = BRIDGE.call("wpclear", index=args.get("index"), cpu=args.get("cpu"))
    return f"Cleared watchpoint(s): {result.get('cleared')}"


def tool_watch_list(args: dict[str, Any]) -> str:
    rows = BRIDGE.call("wplist", cpu=args.get("cpu")).get("watchpoints") or []
    if not rows:
        return "No watchpoints set."
    out = []
    for w in rows:
        line = (
            f"#{w['index']}  0x{int(w['addr']):X}+{w.get('len')}  type={w.get('type')}  "
            f"{'enabled' if w.get('enabled') else 'disabled'}"
        )
        if w.get("condition"):
            line += f"  if {w['condition']}"
        out.append(line)
    return "\n".join(out)


def tool_inputs(args: dict[str, Any]) -> str:
    rows = BRIDGE.call("inputs").get("ports") or []
    if not rows:
        return "No input ports found."
    needle = (args.get("filter") or "").lower()
    out = []
    for port in rows:
        fields = port.get("fields") or []
        if needle:
            fields = [
                f for f in fields
                if needle in str(f.get("name", "")).lower() or needle in str(port["port"]).lower()
            ]
        if not fields:
            continue
        out.append(port["port"])
        for f in fields:
            out.append(f"    {f.get('name')}   (mask=0x{int(f.get('mask', 0)):X})")
    return "\n".join(out) if out else "No matching input fields."


def tool_press(args: dict[str, Any]) -> str:
    port = args["port"]
    field = args["field"]
    hold = float(args.get("hold", 0.15))
    BRIDGE.call("input_set", port=port, field=field, value=int(args.get("value", 1)))
    if args.get("momentary", True):
        # MAME samples inputs once per frame, so a press has to stay asserted
        # across at least a few frames to register.
        time.sleep(hold)
        BRIDGE.call("input_clear", port=port, field=field)
        return f"Pressed and released {port}:{field} (held {hold:.2f}s)."
    return f"Asserted {port}:{field}. Call mame_release to clear it."


def tool_release(args: dict[str, Any]) -> str:
    BRIDGE.call("input_clear", port=args["port"], field=args["field"])
    return f"Released {args['port']}:{args['field']}."


def tool_save_state(args: dict[str, Any]) -> str:
    BRIDGE.call("state_save", file=args["file"])
    return f"Save scheduled to '{args['file']}'. It completes once the machine runs a frame."


def tool_load_state(args: dict[str, Any]) -> str:
    BRIDGE.call("state_load", file=args["file"])
    return f"Load scheduled from '{args['file']}'. It completes once the machine runs a frame."


def tool_trace_start(args: dict[str, Any]) -> str:
    path = args["file"]
    cmd = f"trace {path}"
    if args.get("cpu"):
        cmd += f",{args['cpu']}"
    BRIDGE.call("command", text=cmd)
    return f"Tracing execution to {path}. Stop with mame_trace_stop."


def tool_trace_stop(args: dict[str, Any]) -> str:
    BRIDGE.call("command", text="trace off")
    path = args.get("file")
    if path and os.path.exists(path):
        try:
            with open(path, "r", errors="replace") as handle:
                count = sum(1 for _ in handle)
        except OSError:
            count = -1
        return (
            f"Tracing stopped. {count} lines written to {path}.\n"
            "Read or grep that file directly rather than dumping it here."
        )
    return "Tracing stopped."


# ---------------------------------------------------------------------------
# tool registry
# ---------------------------------------------------------------------------

CPU_PROP = {
    "type": "string",
    "description": "CPU tag, e.g. ':maincpu'. Defaults to ':maincpu'.",
}
ADDR_PROP = {
    "type": ["string", "integer"],
    "description": "Address. Accepts 0xC000, $C000, C000, or decimal.",
}
SPACE_PROP = {
    "type": "string",
    "description": (
        "Address space: 'p' program (default), 'd' data, 'i' I/O, 'o' opcode/direct, "
        "'m' memory region. Use 'm' with cpu set to a region tag to read the raw ROM "
        "image regardless of the current bank."
    ),
}
TIMEOUT_PROP = {
    "type": "number",
    "description": "Seconds to wait for the machine to halt again. Default 5.",
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mame_status",
        "description": "Whether the machine is running or halted, and the current PC.",
        "handler": tool_status,
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "mame_cpus",
        "description": "List debuggable CPUs and their address spaces.",
        "handler": tool_cpus,
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "mame_regions",
        "description": (
            "List memory regions (raw ROM/RAM images). On bank-switched hardware these "
            "let you read the whole ROM regardless of the bank the CPU currently sees."
        ),
        "handler": tool_regions,
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "mame_registers",
        "description": "Read the CPU's register state.",
        "handler": tool_registers,
        "schema": {"type": "object", "properties": {"cpu": CPU_PROP}},
    },
    {
        "name": "mame_read_memory",
        "description": (
            "Read memory as a hex + ASCII dump. Reads are side-effect-free by default, "
            "so peripheral status registers are not disturbed."
        ),
        "handler": tool_read_memory,
        "schema": {
            "type": "object",
            "properties": {
                "addr": ADDR_PROP,
                "len": {"type": "integer", "description": "Bytes to read. Default 64, max 8192."},
                "space": SPACE_PROP,
                "cpu": CPU_PROP,
                "side_effects": {
                    "type": "boolean",
                    "description": (
                        "Allow read side effects. Default false. Only set true when you "
                        "specifically want to observe hardware reacting to a read."
                    ),
                },
            },
            "required": ["addr"],
        },
    },
    {
        "name": "mame_write_memory",
        "description": "Write bytes to memory. Data is a hex string, e.g. '3e01c9'.",
        "handler": tool_write_memory,
        "schema": {
            "type": "object",
            "properties": {
                "addr": ADDR_PROP,
                "data": {"type": "string", "description": "Hex byte string, e.g. '3e01c9'."},
                "space": SPACE_PROP,
                "cpu": CPU_PROP,
                "side_effects": {"type": "boolean"},
            },
            "required": ["addr", "data"],
        },
    },
    {
        "name": "mame_disassemble",
        "description": "Disassemble memory at an address.",
        "handler": tool_disassemble,
        "schema": {
            "type": "object",
            "properties": {
                "addr": ADDR_PROP,
                "len": {"type": "integer", "description": "Bytes to disassemble. Default 64."},
                "cpu": CPU_PROP,
                "opcodes": {"type": "boolean", "description": "Include raw opcode bytes. Default true."},
            },
            "required": ["addr"],
        },
    },
    {
        "name": "mame_step",
        "description": "Step one or more instructions, then report where execution halted.",
        "handler": tool_step,
        "schema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "Instructions to step. Default 1."},
                "cpu": CPU_PROP,
                "timeout": TIMEOUT_PROP,
            },
        },
    },
    {
        "name": "mame_step_over",
        "description": "Step over a subroutine call.",
        "handler": tool_step_over,
        "schema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "Calls to step over. Default 1."},
                "timeout": TIMEOUT_PROP,
            },
        },
    },
    {
        "name": "mame_step_out",
        "description": "Run until the current subroutine returns.",
        "handler": tool_step_out,
        "schema": {"type": "object", "properties": {"timeout": TIMEOUT_PROP}},
    },
    {
        "name": "mame_run",
        "description": (
            "Resume execution. By default waits for the next halt (breakpoint, watchpoint "
            "or timeout) and reports it."
        ),
        "handler": tool_run,
        "schema": {
            "type": "object",
            "properties": {
                "addr": {**ADDR_PROP, "description": "Optional: run until this address."},
                "wait": {"type": "boolean", "description": "Wait for a halt. Default true."},
                "timeout": TIMEOUT_PROP,
            },
        },
    },
    {
        "name": "mame_stop",
        "description": "Halt the machine immediately.",
        "handler": tool_stop,
        "schema": {"type": "object", "properties": {}},
    },
    {
        "name": "mame_break_set",
        "description": (
            "Set a breakpoint. The optional condition is a MAME debugger expression, "
            "e.g. 'A==3' or 'wpaddr>=0xC000'."
        ),
        "handler": tool_break_set,
        "schema": {
            "type": "object",
            "properties": {
                "addr": ADDR_PROP,
                "condition": {"type": "string"},
                "action": {"type": "string", "description": "Debugger command to run on hit."},
                "cpu": CPU_PROP,
            },
            "required": ["addr"],
        },
    },
    {
        "name": "mame_break_clear",
        "description": "Clear one breakpoint by index, or all if index is omitted.",
        "handler": tool_break_clear,
        "schema": {
            "type": "object",
            "properties": {"index": {"type": "integer"}, "cpu": CPU_PROP},
        },
    },
    {
        "name": "mame_break_list",
        "description": "List breakpoints.",
        "handler": tool_break_list,
        "schema": {"type": "object", "properties": {"cpu": CPU_PROP}},
    },
    {
        "name": "mame_watch_set",
        "description": (
            "Set a watchpoint on a memory range. Type is 'r', 'w' or 'rw'. Invaluable for "
            "finding which code touches a given variable."
        ),
        "handler": tool_watch_set,
        "schema": {
            "type": "object",
            "properties": {
                "addr": ADDR_PROP,
                "len": {"type": "integer", "description": "Bytes to watch. Default 1."},
                "type": {"type": "string", "enum": ["r", "w", "rw"]},
                "space": {"type": "string", "description": "Space name, e.g. 'program'. Default 'program'."},
                "condition": {"type": "string"},
                "action": {"type": "string"},
                "cpu": CPU_PROP,
            },
            "required": ["addr"],
        },
    },
    {
        "name": "mame_watch_clear",
        "description": "Clear one watchpoint by index, or all if index is omitted.",
        "handler": tool_watch_clear,
        "schema": {
            "type": "object",
            "properties": {"index": {"type": "integer"}, "cpu": CPU_PROP},
        },
    },
    {
        "name": "mame_watch_list",
        "description": "List watchpoints.",
        "handler": tool_watch_list,
        "schema": {"type": "object", "properties": {"cpu": CPU_PROP}},
    },
    {
        "name": "mame_eval",
        "description": (
            "Evaluate a MAME debugger expression, e.g. 'pc', 'a+2', 'w@0xC000'. "
            "Numbers are hex by default."
        ),
        "handler": tool_eval,
        "schema": {
            "type": "object",
            "properties": {"expression": {"type": "string"}, "cpu": CPU_PROP},
            "required": ["expression"],
        },
    },
    {
        "name": "mame_command",
        "description": (
            "Run a raw MAME debugger console command and return its output. Escape hatch "
            "for anything the other tools don't cover."
        ),
        "handler": tool_command,
        "schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "mame_console",
        "description": "Recent debugger console output.",
        "handler": tool_console,
        "schema": {
            "type": "object",
            "properties": {"since": {"type": "integer", "description": "Sequence number to read from."}},
        },
    },
    {
        "name": "mame_inputs",
        "description": (
            "List input ports and fields -- the machine's front panel controls. "
            "Use filter to narrow by substring."
        ),
        "handler": tool_inputs,
        "schema": {
            "type": "object",
            "properties": {"filter": {"type": "string"}},
        },
    },
    {
        "name": "mame_press",
        "description": (
            "Press a front panel control, to observe how the firmware responds. "
            "By default presses and releases."
        ),
        "handler": tool_press,
        "schema": {
            "type": "object",
            "properties": {
                "port": {"type": "string", "description": "Port tag from mame_inputs."},
                "field": {"type": "string", "description": "Field name from mame_inputs."},
                "value": {"type": "integer", "description": "Value to set. Default 1."},
                "momentary": {"type": "boolean", "description": "Auto-release. Default true."},
                "hold": {"type": "number", "description": "Seconds to hold. Default 0.15."},
            },
            "required": ["port", "field"],
        },
    },
    {
        "name": "mame_release",
        "description": "Release an input field held by mame_press with momentary=false.",
        "handler": tool_release,
        "schema": {
            "type": "object",
            "properties": {"port": {"type": "string"}, "field": {"type": "string"}},
            "required": ["port", "field"],
        },
    },
    {
        "name": "mame_save_state",
        "description": "Snapshot machine state, so an experiment can be repeated from an identical starting point.",
        "handler": tool_save_state,
        "schema": {
            "type": "object",
            "properties": {"file": {"type": "string"}},
            "required": ["file"],
        },
    },
    {
        "name": "mame_load_state",
        "description": "Restore a previously saved machine state.",
        "handler": tool_load_state,
        "schema": {
            "type": "object",
            "properties": {"file": {"type": "string"}},
            "required": ["file"],
        },
    },
    {
        "name": "mame_trace_start",
        "description": (
            "Start logging executed instructions to a file. Traces get very large very "
            "fast -- grep the file rather than reading it whole."
        ),
        "handler": tool_trace_start,
        "schema": {
            "type": "object",
            "properties": {"file": {"type": "string"}, "cpu": CPU_PROP},
            "required": ["file"],
        },
    },
    {
        "name": "mame_trace_stop",
        "description": "Stop execution tracing and report how much was written.",
        "handler": tool_trace_stop,
        "schema": {"type": "object", "properties": {"file": {"type": "string"}}},
    },
]

TOOL_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS}


# ---------------------------------------------------------------------------
# MCP stdio server (JSON-RPC 2.0)
# ---------------------------------------------------------------------------

SERVER_INFO = {"name": "mame-agentbridge", "version": "0.1.0"}
FALLBACK_PROTOCOL = "2024-11-05"


def send_message(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def result_for(req_id: Any, result: dict[str, Any]) -> None:
    send_message({"jsonrpc": "2.0", "id": req_id, "result": result})


def error_for(req_id: Any, code: int, message: str) -> None:
    send_message({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def handle_request(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        client_version = params.get("protocolVersion") or FALLBACK_PROTOCOL
        result_for(
            req_id,
            {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )
        return

    # Notifications carry no id and must not be answered.
    if req_id is None:
        return

    if method == "ping":
        result_for(req_id, {})
        return

    if method == "tools/list":
        result_for(
            req_id,
            {
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "inputSchema": t["schema"],
                    }
                    for t in TOOLS
                ]
            },
        )
        return

    if method == "tools/call":
        name = params.get("name")
        tool = TOOL_BY_NAME.get(name)
        if tool is None:
            error_for(req_id, -32602, f"unknown tool: {name}")
            return
        handler: Callable[[dict[str, Any]], str] = tool["handler"]
        try:
            text = handler(params.get("arguments") or {})
            result_for(req_id, {"content": [{"type": "text", "text": text}]})
        except (BridgeError, ValueError, KeyError, OSError) as exc:
            # Report tool failures as tool results, not protocol errors, so the
            # model can read the message and adapt.
            result_for(
                req_id,
                {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            )
        except Exception as exc:  # noqa: BLE001 - never take the server down
            result_for(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Unexpected error: {exc!r}"}],
                    "isError": True,
                },
            )
        return

    error_for(req_id, -32601, f"method not found: {method}")


def serve() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, list):
            for item in msg:
                handle_request(item)
        elif isinstance(msg, dict):
            handle_request(msg)


def main() -> int:
    parser = argparse.ArgumentParser(description="MCP server for MAME's debugger")
    parser.add_argument("--host", default=os.environ.get("MAME_AGENTBRIDGE_HOST", DEFAULT_HOST))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MAME_AGENTBRIDGE_PORT", DEFAULT_PORT)),
    )
    args = parser.parse_args()

    global BRIDGE
    BRIDGE = Bridge(args.host, args.port)
    try:
        serve()
    except KeyboardInterrupt:
        pass
    finally:
        BRIDGE.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
