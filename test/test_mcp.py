#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# copyright-holders: ajxs
"""Drive mame_mcp.py over stdio against the fake bridge and check every tool."""
import json
import subprocess
import sys
import time

import os
SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp", "mame_mcp.py")
PORT = sys.argv[1] if len(sys.argv) > 1 else "8199"

proc = subprocess.Popen(
    [sys.executable, SERVER, "--port", PORT],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)

nid = [0]


def call(method, params=None, notify=False):
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notify:
        nid[0] += 1
        msg["id"] = nid[0]
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    if notify:
        return None
    line = proc.stdout.readline()
    if not line:
        err = proc.stderr.read()
        raise SystemExit("server died. stderr:\n" + err)
    return json.loads(line)


def tool(name, args=None):
    r = call("tools/call", {"name": name, "arguments": args or {}})
    res = r.get("result", {})
    text = "".join(c.get("text", "") for c in res.get("content", []))
    return res.get("isError", False), text


failures = []
STEP_COUNT_SEEN = [None]


def check(label, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print("[%s] %s%s" % (status, label, ("  -- " + detail) if detail and not cond else ""))
    if not cond:
        failures.append(label)


# --- protocol handshake ---
r = call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"}})
check("initialize", r.get("result", {}).get("serverInfo", {}).get("name") == "mame-agentbridge", str(r))
check("protocol echoed", r["result"]["protocolVersion"] == "2024-11-05", str(r))

call("notifications/initialized", {}, notify=True)

r = call("tools/list")
tools = r["result"]["tools"]
check("tools/list returns tools", len(tools) >= 25, "got %d" % len(tools))
check("all tools have schemas", all("inputSchema" in t and "description" in t for t in tools))
check("ping works", call("ping").get("result") == {})

# --- individual tools ---
err, text = tool("mame_status")
check("mame_status", not err and "pc=0x4A12" in text, text)

err, text = tool("mame_cpus")
check("mame_cpus", not err and "hd6303y" in text, text)

err, text = tool("mame_regions")
check("mame_regions", not err and "32768" in text, text)

err, text = tool("mame_registers")
check("mame_registers", not err and "PC=4A12" in text, text)

err, text = tool("mame_read_memory", {"addr": "0xC000", "len": 32})
check("mame_read_memory hexdump", not err and "00C000" in text and "ABCDEFG" in text, text)

err, text = tool("mame_read_memory", {"addr": "$C000", "len": 16})
check("addr parses $hex", not err and "00C000" in text, text)

err, text = tool("mame_read_memory", {"addr": "c000", "len": 16})
check("addr parses bare hex", not err and "00C000" in text, text)

err, text = tool("mame_read_memory", {"addr": 49152, "len": 16})
check("addr parses decimal int", not err and "00C000" in text, text)

err, text = tool("mame_write_memory", {"addr": "0xC000", "data": "3e 01 c9"})
check("mame_write_memory", not err and "Wrote 3 byte" in text, text)

err, text = tool("mame_disassemble", {"addr": "0x4A12", "len": 8})
check("mame_disassemble reads file", not err and "LDAA" in text, text)

err, text = tool("mame_eval", {"expression": "pc"})
check("mame_eval", not err and "0xC000" in text, text)

err, text = tool("mame_command", {"text": "help"})
check("mame_command", not err and "ok: help" in text, text)

err, text = tool("mame_console")
check("mame_console", not err and "breakpoint" in text, text)

# stepping must poll through the "run" phase before reporting the halt
t0 = time.time()
err, text = tool("mame_step", {"count": 5})
check("mame_step waits for halt", not err and "Halted" in text and "pc=0x4A12" in text, text)
check("mame_step actually polled", time.time() - t0 >= 0.03, "%.3fs" % (time.time() - t0))

import socket as _s
_c = _s.create_connection(("127.0.0.1", int(PORT)))
_c.sendall(b'{"id":999,"cmd":"laststep","args":{}}\n')
_resp = json.loads(_c.recv(65536).decode().strip())
STEP_COUNT_SEEN[0] = _resp.get("result", {}).get("count")
_c.close()

# the count must survive MCP -> bridge; it was silently lost when the
# parameter was named "n" (dkjson reads a numeric n key as an array length)
err, text = tool("mame_command", {"text": "__probe_step_count"})
_, probe = tool("mame_status")
check("step count reached the bridge", STEP_COUNT_SEEN[0] == 5,
      "bridge saw count=%r" % (STEP_COUNT_SEEN[0],))

err, text = tool("mame_step_over", {"count": 2})
check("mame_step_over", not err and "Halted" in text, text)

err, text = tool("mame_step_out")
check("mame_step_out", not err and "Halted" in text, text)

err, text = tool("mame_run", {"timeout": 3})
check("mame_run waits", not err and "Halted" in text, text)

err, text = tool("mame_run", {"wait": False})
check("mame_run no-wait", not err and "Not waiting" in text, text)

err, text = tool("mame_stop")
check("mame_stop", not err and "state=stop" in text, text)

err, text = tool("mame_break_set", {"addr": "0x4A12", "condition": "A==3"})
check("mame_break_set", not err and "Breakpoint 1 set at 0x4A12" in text, text)

err, text = tool("mame_break_list")
check("mame_break_list", not err and "0x4A12" in text and "if A==3" in text, text)

err, text = tool("mame_break_clear", {"index": 1})
check("mame_break_clear", not err and "Cleared" in text, text)

err, text = tool("mame_watch_set", {"addr": "0xC000", "len": 2, "type": "w"})
check("mame_watch_set", not err and "0xC000" in text, text)

err, text = tool("mame_watch_list")
check("mame_watch_list", not err and "type=w" in text, text)

err, text = tool("mame_watch_clear")
check("mame_watch_clear", not err and "Cleared" in text, text)

err, text = tool("mame_inputs")
check("mame_inputs", not err and "EDIT" in text and ":PANEL" in text, text)

err, text = tool("mame_inputs", {"filter": "store"})
check("mame_inputs filter", not err and "STORE" in text and "EDIT" not in text, text)

err, text = tool("mame_press", {"port": ":PANEL", "field": "EDIT", "hold": 0.05})
check("mame_press", not err and "Pressed and released" in text, text)

err, text = tool("mame_press", {"port": ":PANEL", "field": "EDIT", "momentary": False})
check("mame_press held", not err and "Asserted" in text, text)

err, text = tool("mame_release", {"port": ":PANEL", "field": "EDIT"})
check("mame_release", not err and "Released" in text, text)

err, text = tool("mame_save_state", {"file": "test.sta"})
check("mame_save_state", not err and "scheduled" in text.lower(), text)

err, text = tool("mame_load_state", {"file": "test.sta"})
check("mame_load_state", not err and "scheduled" in text.lower(), text)

# --- error handling ---
err, text = tool("mame_read_memory", {})           # missing required 'addr'
check("missing required arg -> isError", err and "Error" in text, text)

err, text = tool("mame_read_memory", {"addr": "not_an_address"})
check("unparseable addr -> isError", err and "Error" in text, text)

err, text = tool("mame_command", {})               # missing required 'text'
check("missing arg on command -> isError", err, text)

r = call("tools/call", {"name": "does_not_exist", "arguments": {}})
check("unknown tool -> JSON-RPC error", "error" in r, str(r))

r = call("nonexistent/method")
check("unknown method -> error", "error" in r and r["error"]["code"] == -32601, str(r))

err, text = tool("mame_status")
check("server still alive after errors", not err and "state=" in text, text)

proc.stdin.close()
proc.terminate()

print()
if failures:
    print("FAILED (%d): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("All checks passed.")
