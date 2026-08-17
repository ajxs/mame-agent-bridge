#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# copyright-holders: ajxs
"""Stand-in for the agentbridge Lua plugin, so the MCP server can be tested
without a built MAME. Mimics the plugin's line-delimited JSON protocol.
"""
import json
import socket
import sys
import threading

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8199

STATE = {"run_calls": 0, "writes": [], "inputs": [], "commands": []}


def handle(cmd, args):
    if cmd == "ping":
        return {"pong": True, "version": "0.1.0", "debugger": True}
    if cmd == "status":
        # First poll after a resume reports "run", then it halts -- exercises
        # the MCP server's wait_for_halt polling loop.
        if STATE["run_calls"] > 0:
            STATE["run_calls"] -= 1
            return {"state": "run", "cpu": ":maincpu"}
        return {"state": "stop", "cpu": ":maincpu", "pc": 0x4A12}
    if cmd == "cpus":
        return {"cpus": [{"tag": ":maincpu", "name": "hd6303y", "spaces": ["program", "data"]}]}
    if cmd == "regions":
        return {"regions": [{"tag": ":maincpu", "size": 32768, "bitwidth": 8, "endianness": "big"}]}
    if cmd == "registers":
        return {"cpu": ":maincpu", "registers": [
            {"name": "PC", "value": 0x4A12, "writeable": True},
            {"name": "A", "value": 0x03, "writeable": True},
        ]}
    if cmd == "read":
        n = args.get("len", 16)
        data = "".join("%02x" % ((0x41 + i) & 0xFF) for i in range(n))
        return {"addr": args.get("addr", 0), "len": n, "data": data,
                "space": args.get("space"), "cpu": args.get("cpu")}
    if cmd == "write":
        STATE["writes"].append(args)
        return {"addr": args.get("addr"), "written": len(args.get("data", "")) // 2}
    if cmd == "disasm":
        with open(args["file"], "w") as fh:
            fh.write("4A12: 86 03      LDAA #$03\n4A14: B7 80 00   STAA $8000\n")
        return {"output": ["Disassembled 2 instructions"], "file": args["file"]}
    if cmd == "expr":
        return {"expression": args.get("expression"), "value": 0xC000}
    if cmd == "command":
        STATE["commands"].append(args.get("text"))
        return {"output": ["ok: " + str(args.get("text"))]}
    if cmd == "console":
        return {"lines": ["Stopped at breakpoint 1"], "seq": 42}
    if cmd in ("step", "over", "out", "run"):
        STATE["run_calls"] = 2
        STATE["last_step"] = args.get("count")
        return {"scheduled": cmd, "count_seen": args.get("count")}
    if cmd == "stop":
        STATE["run_calls"] = 0
        return {"state": "stop"}
    if cmd == "bpset":
        return {"index": 1, "addr": args.get("addr")}
    if cmd == "bpclear":
        return {"cleared": args.get("index", "all")}
    if cmd == "bplist":
        return {"breakpoints": [{"index": 1, "addr": 0x4A12, "enabled": True, "condition": "A==3"}]}
    if cmd == "wpset":
        return {"index": 1, "addr": args.get("addr"), "len": args.get("len"), "type": args.get("type")}
    if cmd == "wpclear":
        return {"cleared": args.get("index", "all")}
    if cmd == "wplist":
        return {"watchpoints": [{"index": 1, "addr": 0xC000, "len": 2, "type": "w", "enabled": True}]}
    if cmd == "inputs":
        return {"ports": [{"port": ":PANEL", "fields": [
            {"name": "EDIT", "mask": 1, "maxvalue": 1},
            {"name": "STORE", "mask": 2, "maxvalue": 1}]}]}
    if cmd in ("input_set", "input_clear"):
        STATE["inputs"].append((cmd, args.get("port"), args.get("field")))
        return {"port": args.get("port"), "field": args.get("field")}
    if cmd in ("state_save", "state_load"):
        return {"scheduled": cmd, "file": args.get("file")}
    if cmd == "laststep":
        return {"count": STATE.get("last_step")}
    raise ValueError("unknown command: %s" % cmd)


def serve(conn):
    buf = b""
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line.strip():
                continue
            req = json.loads(line)
            try:
                res = {"id": req.get("id"), "ok": True, "result": handle(req["cmd"], req.get("args") or {})}
            except Exception as exc:
                res = {"id": req.get("id"), "ok": False, "error": str(exc)}
            conn.sendall((json.dumps(res) + "\n").encode())


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(5)
    print("fake bridge listening on %d" % PORT, file=sys.stderr)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=serve, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
