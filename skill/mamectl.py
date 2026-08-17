#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# copyright-holders: ajxs
"""Self-contained client for MAME's agentbridge debugger plugin.

Designed to be driven by an agent with no human in the loop: it manages its
own connection, starts its own relay when needed, and recovers from the
lockout that MAME's single-client socket otherwise causes.

Target agnostic - it never assumes a CPU, memory map or input layout. Use
`discover` to ask the machine what it is.

    mamectl.py discover
    mamectl.py read 8000 100
    mamectl.py dasm 7D30 40
    mamectl.py probe 8000 1000 --press :kc9:"Portamento On/Off"
    mamectl.py writer 8654 --midi "90 3C 64"
    mamectl.py codediff --midi "90 3C 64" "80 3C 00"

All addresses and lengths are HEX, with or without a 0x prefix.
"""
import argparse
import bisect
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time

BRIDGE_PORT = int(os.environ.get("MAME_AGENTBRIDGE_PORT", "8123"))
RELAY_PORT = int(os.environ.get("MAME_AGENTBRIDGE_RELAY", "8124"))
STATE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "mame-agentbridge")
TMP = os.path.join(STATE_DIR, "tmp")

# Plugin version this client expects. A MAME left running with an older copy
# of init.lua silently behaves differently, which is expensive to debug, so
# mismatches are reported loudly.
WANT_PLUGIN = "0.2.0"

_sock = None
_buf = b""
_id = [0]


def hx(v):
    """Parse a hex string/int. Debugger numbers are hex, so default to it."""
    if isinstance(v, int):
        return v
    s = str(v).strip().lower().replace("_", "")
    if s.startswith("0x"):
        s = s[2:]
    elif s.startswith("$"):
        s = s[1:]
    return int(s, 16)


# ---------------------------------------------------------------------------
# symbols: turn raw addresses back into the names in your disassembly
# ---------------------------------------------------------------------------

class Symbols:
    """Address -> name lookup, loaded from an assembler listing or symbol file.

    The primary source is the Symbol Table an AS (asl) listing ends with. That
    section is preferred over the listing body because the body's layout is
    configurable (`-listline-prefix`, `-listradix`) and so differs between
    projects, whereas the symbol table's format is stable. It is also more
    complete, and its type column marks code symbols - which is what
    distinguishes a genuine address from a constant, including for low
    addresses like an interrupt vector.

    Also accepts `ADDR name` / `name ADDR` / `name EQU 1234h` symbol files.
    """

    # ` NAME :   ADDR C |` - several entries may share a line, `*` marks unused,
    # and values that are not numeric (asl records strings too) are skipped.
    SYMTAB = re.compile(r"\*?\s*([A-Za-z_.$][\w.$]*)\s*:\s*([0-9A-Fa-f]+)\s+([A-Za-z-])\s*\|")
    # fallback for listings whose symbol table was suppressed
    LST = re.compile(r"^\s*\d+/\s*([0-9A-Fa-f]+)\s*:\s*(.*?)\s*$")
    LST_EQU = re.compile(r"^=([0-9A-Fa-f]+)H\s+([A-Za-z_.$][\w.$]*)\s*:")
    LST_LBL = re.compile(r"^(?:[0-9A-Fa-f]{2}\s+)*([A-Za-z_.$][\w.$]*)\s*:(?:\s|$)")
    EQU = re.compile(r"^\s*([A-Za-z_.$][\w.$]*)\s*:?\s*(?:EQU|=)\s*[\$#]?([0-9A-Fa-f]+)[Hh]?\s*$", re.I)
    TWO = re.compile(r"^\s*(?:0x)?([0-9A-Fa-f]{2,8})[\s:]+([A-Za-z_.$][\w.$]*)\s*$")
    TWO_R = re.compile(r"^\s*([A-Za-z_.$][\w.$]*)[\s:]+(?:0x|\$)?([0-9A-Fa-f]{2,8})[Hh]?\s*$")
    WORD = re.compile(r"[A-Za-z_.$][\w.$]{2,}")

    def __init__(self):
        self.by_addr = {}
        self.code = set()          # addresses the assembler typed as code
        self.format = None         # which handler parsed the last file
        self._sorted = None

    def add(self, addr, name, kind=None):
        """Record a symbol. Code symbols outrank anything already recorded.

        Symbol tables are usually alphabetical, so plain first-wins would let a
        constant that merely equals 0x28 claim the address of the interrupt
        vector that lives there. A symbol the assembler typed as code is the
        better answer for an address, whatever order it arrived in.
        """
        if kind == "C":
            self.code.add(addr)
            self.by_addr[addr] = name
        elif addr not in self.code:
            self.by_addr.setdefault(addr, name)
        self._sorted = None

    # -- format handlers ----------------------------------------------------
    # Each is (name, detector, parser). Supporting another assembler means
    # adding one entry; `dasm -s` output would slot in here alongside asl.

    def _formats(self):
        return (
            ("asl-symtab", lambda t, l: "Symbol Table" in t, self._parse_asl_symtab),
            ("asl-listing", lambda t, l: sum(1 for x in l[:500] if self.LST.match(x)) > 20,
             self._parse_asl_listing),
            ("generic", lambda t, l: True, self._parse_generic),
        )

    def _parse_asl_symtab(self, text, lines):
        """The `NAME : VALUE T |` table an asl listing ends with.

        Preferred over the listing body: the body's layout shifts with
        -listline-prefix / -listradix, while this section is stable, more
        complete, and types its entries.
        """
        for m in self.SYMTAB.finditer(text[text.find("Symbol Table"):]):
            self.add(int(m.group(2), 16), m.group(1), m.group(3))

    def _parse_asl_listing(self, text, lines):
        """Fallback for listings whose symbol table was suppressed."""
        for line in lines:
            m = self.LST.match(line)
            if not m:
                continue
            addr, rest = int(m.group(1), 16), m.group(2)
            e = self.LST_EQU.match(rest)
            if e:
                self.add(int(e.group(1), 16), e.group(2))
                continue
            l = self.LST_LBL.match(rest)
            if l:
                self.add(addr, l.group(1), "C")

    def _parse_generic(self, text, lines):
        """`ADDR name`, `name ADDR`, or `name EQU 1234h`."""
        for line in lines:
            for rx, ai, ni in ((self.EQU, 2, 1), (self.TWO, 1, 2), (self.TWO_R, 2, 1)):
                m = rx.match(line)
                if m:
                    self.add(int(m.group(ai), 16), m.group(ni))
                    break

    def load(self, path):
        try:
            text = open(path, errors="replace").read()
        except OSError as exc:
            raise SystemExit("cannot read symbols from %s: %s" % (path, exc))
        before = len(self.by_addr)
        lines = text.splitlines()
        for name, detect, parse in self._formats():
            if detect(text, lines):
                parse(text, lines)
                self.format = name
                break
        self._restore_case(text)
        return len(self.by_addr) - before

    def _restore_case(self, text):
        """Recover original capitalisation, when the file happens to show it.

        asl's symbol table uppercases names (its symbols are case-insensitive).
        Matching them against the mixed-case spellings appearing anywhere else
        in the file is purely cosmetic and format-independent - it looks at
        word tokens, not at line layout - so it degrades to leaving names
        uppercase rather than failing.
        """
        spelling = {}
        for w in self.WORD.findall(text):
            if not w.isupper():
                spelling.setdefault(w.upper(), w)
        if not spelling:
            return
        for addr, name in self.by_addr.items():
            if name.isupper() and name in spelling:
                self.by_addr[addr] = spelling[name]

    def _order(self):
        if self._sorted is None:
            self._sorted = sorted(self.by_addr)
        return self._sorted

    def exact(self, addr):
        return self.by_addr.get(addr)

    def addr_name(self, value, minimum=0x100):
        """Name a value only when it is plausibly an address.

        Symbol files carry constants as well as addresses (`FLAG EQU 8`), so
        matching a small register value against them produces confident
        nonsense. A magnitude floor applies here even to code symbols: an
        interrupt vector really does live at 0x28, but a register holding 8 is
        far more likely to be the number 8. `fmt()` has no such doubt, because
        it is only ever given something already known to be an address.
        """
        return self.by_addr.get(value) if value >= minimum else None

    def nearest(self, addr, window=0x400):
        """Nearest symbol at or below addr, within `window` bytes."""
        order = self._order()
        if not order:
            return None, 0
        i = bisect.bisect_right(order, addr) - 1
        if i < 0:
            return None, 0
        base = order[i]
        if addr - base > window:
            return None, 0
        return self.by_addr[base], addr - base

    def fmt(self, addr, exact_only=False):
        """'7D30 <routine+0x13>' when a symbol is known, else plain '7D30'."""
        name = self.exact(addr)
        if name:
            return "%04X <%s>" % (addr, name)
        if exact_only:
            return "%04X" % addr
        name, off = self.nearest(addr)
        if name:
            return "%04X <%s+0x%X>" % (addr, name, off)
        return "%04X" % addr

    def annotate(self, text):
        """Name any hex literal in an operand that resolves to a symbol."""
        if not self.by_addr:
            return text
        seen = []
        for m in re.finditer(r"[\$#]([0-9A-Fa-f]{3,4})\b", text):
            n = self.exact(int(m.group(1), 16))
            if n and n not in seen:
                seen.append(n)
        return text + ("   ; " + ", ".join(seen) if seen else "")

    def __bool__(self):
        return bool(self.by_addr)


SYMS = Symbols()


def load_symbol_args(paths):
    """Load --symbols arguments, falling back to $MAME_SYMBOLS."""
    if not paths:
        env = os.environ.get("MAME_SYMBOLS")
        paths = [p for p in env.split(os.pathsep) if p] if env else []
    total = 0
    for p in paths:
        total += SYMS.load(os.path.expanduser(p))
    if total:
        print("(%d symbols loaded, format: %s)" % (total, SYMS.format), file=sys.stderr)


# ---------------------------------------------------------------------------
# relay: holds one permanent upstream connection and re-serves it locally
# ---------------------------------------------------------------------------

def relay_main():
    import threading
    up = {"sock": None, "buf": b""}
    lock = threading.Lock()

    def connect_up(budget):
        """Try to reach MAME for up to `budget` seconds. Never block forever:
        a client waiting on a dead upstream must get an error, not a hang."""
        deadline = time.time() + budget
        delay = 0.5
        while True:
            try:
                s = socket.create_connection(("127.0.0.1", BRIDGE_PORT), timeout=15)
                s.settimeout(30)
                up["sock"], up["buf"] = s, b""
                print("relay: upstream connected", file=sys.stderr, flush=True)
                return True
            except OSError:
                if time.time() >= deadline:
                    return False
                time.sleep(delay)
                delay = min(delay * 1.5, 3.0)

    def forward(line):
        for attempt in range(2):
            if up["sock"] is None and not connect_up(6):
                return json.dumps({"ok": False,
                                   "error": "upstream lost: MAME is not running"}).encode()
            try:
                up["sock"].sendall(line + b"\n")
                while b"\n" not in up["buf"]:
                    chunk = up["sock"].recv(65536)
                    if not chunk:
                        raise OSError("upstream closed")
                    up["buf"] += chunk
                reply, up["buf"] = up["buf"].split(b"\n", 1)
                return reply
            except OSError as exc:
                up["sock"] = None
                if attempt:
                    return json.dumps({"ok": False,
                                       "error": "upstream lost: %s" % exc}).encode()
        return b'{"ok":false,"error":"unreachable"}'

    # Bounded initial connect, so a relay started against a MAME that never
    # appears exits instead of lingering.
    if not connect_up(90):
        print("relay: MAME never appeared, exiting", file=sys.stderr, flush=True)
        sys.exit(0)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", RELAY_PORT))
    srv.listen(8)
    print("relay: listening on %d" % RELAY_PORT, file=sys.stderr, flush=True)

    def keepalive():
        # stops the plugin's idle timer from ever dropping us
        while True:
            time.sleep(5)
            with lock:
                forward(b'{"id":0,"cmd":"ping","args":{}}')
    threading.Thread(target=keepalive, daemon=True).start()

    while True:
        conn, _ = srv.accept()
        buf = b""
        try:
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    with lock:
                        reply = forward(line)
                    conn.sendall(reply + b"\n")
        except OSError:
            pass
        finally:
            conn.close()


def ensure_relay():
    """Start the relay if nothing is serving, and wait for it."""
    try:
        socket.create_connection(("127.0.0.1", RELAY_PORT), timeout=2).close()
        return True
    except OSError:
        pass
    os.makedirs(STATE_DIR, exist_ok=True)
    log = open(os.path.join(STATE_DIR, "relay.log"), "ab")
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--serve-relay"],
                     stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                     start_new_session=True)
    for _ in range(40):
        time.sleep(0.5)
        try:
            socket.create_connection(("127.0.0.1", RELAY_PORT), timeout=2).close()
            return True
        except OSError:
            continue
    return False


# ---------------------------------------------------------------------------
# request plumbing
# ---------------------------------------------------------------------------

class Down(Exception):
    pass


def call(cmd, **args):
    global _sock, _buf
    if _sock is None:
        if not ensure_relay():
            raise Down(
                "No connection to MAME.\n"
                "Start it with BOTH flags, e.g.:  mame <system> -debug -plugin agentbridge\n"
                "(-debug alone leaves the plugin inactive; without the plugin nothing listens)")
        _sock = socket.create_connection(("127.0.0.1", RELAY_PORT), timeout=60)
        _sock.settimeout(60)
        _buf = b""
    _id[0] += 1
    _sock.sendall((json.dumps({"id": _id[0], "cmd": cmd, "args": args}) + "\n").encode())
    while b"\n" not in _buf:
        chunk = _sock.recv(65536)
        if not chunk:
            raise Down("connection to MAME closed - it may have exited or crashed")
        _buf += chunk
    line, _buf = _buf.split(b"\n", 1)
    msg = json.loads(line)
    if not msg.get("ok"):
        err = str(msg.get("error"))
        if "upstream lost" in err or "unreachable" in err:
            raise Down("MAME is not reachable: %s" % err)
        raise SystemExit("ERROR (%s): %s" % (cmd, err))
    return msg.get("result") or {}


def raw(text):
    return call("command", text=text).get("output", [])


def tmpfile(suffix):
    os.makedirs(TMP, exist_ok=True)
    return os.path.join(TMP, "mamectl_%d%s" % (os.getpid(), suffix))


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------

def hexdump(data, base):
    b = bytes.fromhex(data)
    out = []
    for off in range(0, len(b), 16):
        row = b[off:off + 16]
        line = "%04X  %-47s  %s" % (
            base + off, " ".join("%02x" % c for c in row),
            "".join(chr(c) if 32 <= c < 127 else "." for c in row))
        # name the row when a symbol lands on it, so RAM dumps read as variables
        names = [SYMS.exact(base + off + i) for i in range(len(row))]
        names = [n for n in names if n]
        if names:
            line += "  <" + ", ".join(names[:3]) + (" ..." if len(names) > 3 else "") + ">"
        out.append(line)
    return "\n".join(out)


DLINE = re.compile(r"^\s*([0-9A-Fa-f]{1,8}):\s+((?:[0-9A-Fa-f]{2} )+)\s*(.*)$")


def dasm_rows(start, length):
    path = tmpfile(".asm")
    if os.path.exists(path):
        os.unlink(path)
    # numbers in debugger commands are expressions with a HEX default base
    raw("dasm %s,%X,%X,1" % (path, start, length))
    time.sleep(0.15)
    rows = []
    if os.path.exists(path):
        for ln in open(path, errors="replace").read().splitlines():
            m = DLINE.match(ln)
            if m:
                rows.append((int(m.group(1), 16), m.group(2).strip(), m.group(3).strip()))
        os.unlink(path)
    return rows


def sync_dasm(target, back=48, forward=48):
    """Disassemble with correct alignment around a known instruction boundary.

    Variable-length ISAs desynchronise if you start mid-instruction, so try
    each start in a window and keep those whose stream lands exactly on the
    known-good boundary. The earliest gives the most valid leading context.
    """
    best = target
    for start in range(max(0, target - back), target):
        if any(a == target for a, _, _ in dasm_rows(start, (target - start) + 4)):
            best = start
            break
    return dasm_rows(best, (target - best) + forward)


def print_dasm(rows, mark=None):
    for addr, code, text in rows:
        label = SYMS.exact(addr)
        if label:
            print("%s:" % label)
        flag = "   <==" if addr == mark else ""
        print("%04X:  %-14s %s%s" % (addr, code, SYMS.annotate(text), flag))


CALL_MNEMONICS = ("CALL", "CALT", "CALF", "JSR", "BSR", "RST", "RCALL", "SCALL")


def looks_like_return_addr(addr, rom_hi):
    """True if `addr` is immediately preceded by something that decodes as a call.

    Heuristic backtrace for CPUs with no frame pointer: a stacked value is a
    plausible return address if the instruction ending exactly at it is a call.
    """
    if not (0 < addr <= rom_hi):
        return None
    for back in range(1, 6):
        for a, _, text in dasm_rows(addr - back, back + 2):
            if a == addr - back and any(text.upper().startswith(m) for m in CALL_MNEMONICS):
                # confirm the instruction ends exactly where the return lands
                nxt = [x for x, _, _ in dasm_rows(addr - back, back + 2) if x > a]
                if nxt and nxt[0] == addr:
                    return text
    return None


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def wait_stop(timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        st = call("status")
        if st.get("state") == "stop":
            return st
        time.sleep(0.03)
    return None


def cmd_discover(a):
    st = call("status")
    print("state: %s   pc: %s" % (st.get("state"),
          ("%04X" % st["pc"]) if st.get("pc") is not None else "?"))
    print("\n== cpus ==")
    for c in call("cpus").get("cpus", []):
        print("  %s  (%s)  spaces: %s" % (c["tag"], c.get("name"),
                                          ", ".join(c.get("spaces") or [])))
    print("\n== regions ==")
    for r in call("regions").get("regions", []):
        print("  %-24s %7d bytes  %d-bit %s" % (r["tag"], r.get("size", 0),
                                                r.get("bitwidth", 0),
                                                r.get("endianness", "")))
    print("\n== memory map ==")
    path = tmpfile(".map")
    raw("memdump %s" % path)
    time.sleep(0.3)
    if os.path.exists(path):
        lines = open(path, errors="replace").read().splitlines()
        for ln in lines[:a.map_lines]:
            print("  " + ln)
        if len(lines) > a.map_lines:
            print("  ... %d more lines (rerun with --map-lines)" % (len(lines) - a.map_lines))
        os.unlink(path)
    print("\n== input ports ==")
    for p in call("inputs").get("ports", []):
        names = [f["name"] for f in p.get("fields", [])]
        print("  %-28s %s" % (p["port"], ", ".join(names[:6]) +
                              (" ..." if len(names) > 6 else "")))


def cmd_status(a):
    st = call("status")
    print(json.dumps(st, indent=2))


def cmd_regs(a):
    r = call("registers", cpu=a.cpu)
    print("  ".join("%s=%X" % (e["name"], e["value"]) for e in r.get("registers", [])))


def cmd_read(a):
    r = call("read", addr=hx(a.addr), len=hx(a.len), space=a.space, cpu=a.cpu)
    print(hexdump(r["data"], r["addr"]))


def cmd_write(a):
    r = call("write", addr=hx(a.addr), data=a.data.replace(" ", ""),
             space=a.space, cpu=a.cpu)
    print("wrote %d byte(s) at %04X" % (r.get("written", 0), hx(a.addr)))


def cmd_dasm(a):
    print_dasm(sync_dasm(hx(a.addr), back=hx(a.back), forward=hx(a.len)), mark=hx(a.addr))


def cmd_step(a):
    call({"step": "step", "over": "over", "out": "out"}[a.kind],
         count=hx(a.count) if a.kind != "out" else None)
    st = wait_stop()
    print(json.dumps(st or {"state": "run", "timed_out": True}, indent=2))


def cmd_run(a):
    call("run", **({"addr": hx(a.addr)} if a.addr else {}))
    if a.wait:
        st = wait_stop(float(a.timeout))
        print(json.dumps(st or {"state": "run", "timed_out": True}, indent=2))
    else:
        print("resumed")


def cmd_stop(a):
    call("stop")
    print(json.dumps(wait_stop(5) or {}, indent=2))


def cmd_bp(a):
    if a.action == "set":
        print(json.dumps(call("bpset", addr=hx(a.addr), condition=a.condition), indent=2))
    elif a.action == "clear":
        print(json.dumps(call("bpclear", index=a.index), indent=2))
    else:
        print(json.dumps(call("bplist"), indent=2))


def cmd_wp(a):
    if a.action == "set":
        print(json.dumps(call("wpset", addr=hx(a.addr), len=hx(a.len),
                              type=a.type, space=a.space), indent=2))
    elif a.action == "clear":
        print(json.dumps(call("wpclear", index=a.index), indent=2))
    else:
        print(json.dumps(call("wplist", space=a.space), indent=2))


def split_press(spec):
    """':PORT:Field Name' -> (':PORT', 'Field Name')"""
    body = spec[1:] if spec.startswith(":") else spec
    port, _, field = body.partition(":")
    if not field:
        raise SystemExit("--press wants :PORT:FIELD, e.g. :kc9:\"Portamento On/Off\"")
    return ":" + port, field


def press(spec, hold=0.4):
    port, field = split_press(spec)
    call("input_set", port=port, field=field, value=1)
    time.sleep(hold)
    call("input_clear", port=port, field=field)


def cmd_press(a):
    press(a.press, float(a.hold))
    print("pressed %s" % a.press)


def cmd_inputs(a):
    for p in call("inputs").get("ports", []):
        names = [f["name"] for f in p.get("fields", [])]
        if a.filter and a.filter.lower() not in p["port"].lower() \
                and not any(a.filter.lower() in n.lower() for n in names):
            continue
        print("%s" % p["port"])
        for n in names:
            if not a.filter or a.filter.lower() in n.lower() \
                    or a.filter.lower() in p["port"].lower():
                print("    %s" % n)


def cmd_eval(a):
    print(json.dumps(call("expr", expression=a.expression, cpu=a.cpu), indent=2))


def cmd_cmd(a):
    for ln in raw(a.text):
        print(ln)


def snapshot(base, length, chunk=0x400):
    call("stop")
    time.sleep(0.15)
    out = bytearray()
    off = 0
    while off < length:
        n = min(chunk, length - off)
        out += bytes.fromhex(call("read", addr=base + off, len=n, space="p")["data"])
        off += n
    return bytes(out)


SNAP_SLOT = "agentbridge_tmp"


def state_push():
    """Save machine state so an experiment can be undone.

    Pressing panel controls can permanently alter NVRAM - patch data, settings,
    calibration - so experiments are destructive unless bracketed like this.
    save/load are *scheduled*, so the machine must run a frame to complete them.
    """
    call("state_save", file=SNAP_SLOT)
    call("run")
    time.sleep(0.4)
    call("stop")
    print("state saved to slot '%s'" % SNAP_SLOT)


def state_pop():
    call("state_load", file=SNAP_SLOT)
    call("run")
    time.sleep(0.4)
    print("state restored from slot '%s'" % SNAP_SLOT)


def cmd_probe(a):
    """Controlled diff: isolate the bytes a stimulus changes from natural churn."""
    base, length, dwell = hx(a.addr), hx(a.len), float(a.dwell)
    print("probing %04X..%04X, stimulus=%s" % (base, base + length - 1,
          a.press or (a.midi and " ".join(a.midi)) or "(none)"))
    if a.snapshot:
        call("stop")
        state_push()

    snap_a = snapshot(base, length)
    call("run")
    time.sleep(dwell)
    snap_b = snapshot(base, length)
    churn = {i for i in range(length) if snap_a[i] != snap_b[i]}
    print("control: %d byte(s) change on their own" % len(churn))

    call("run")
    time.sleep(0.1)
    stimulate(a)
    time.sleep(max(0.0, dwell - 0.5))
    snap_c = snapshot(base, length)

    hits = [i for i in range(length) if snap_b[i] != snap_c[i] and i not in churn]
    print("candidates: %d\n" % len(hits))
    for i in hits:
        old, new = snap_b[i], snap_c[i]
        print("  %s: %02X -> %02X   (bits %s)" % (
            SYMS.fmt(base + i), old, new,
            " ".join("%d" % b for b in range(8) if (old ^ new) >> b & 1)))

    # evenly spaced hits almost always mean an array of per-object structures
    if len(hits) > 2:
        deltas = {hits[i + 1] - hits[i] for i in range(len(hits) - 1)}
        if len(deltas) == 1:
            stride = deltas.pop()
            print("\n  NOTE: %d hits evenly spaced by 0x%X -- likely an array of"
                  " structures.\n  Confirm the real base from code (`writer`);"
                  " the lowest hit is usually a field, not the base."
                  "\n  Inspect the layout with:  array %X %X %d"
                  % (len(hits), stride, base + hits[0], stride, len(hits)))
    if a.snapshot:
        state_pop()
    else:
        call("run")


def cmd_writer(a):
    """Watchpoint an address, apply a stimulus, and disassemble whatever wrote it."""
    addr = hx(a.addr)
    if a.snapshot:
        call("stop")
        state_push()
    call("wpclear")
    seq = call("console").get("seq")
    idx = call("wpset", addr=addr, len=hx(a.len), type="w", space=a.space).get("index")
    print("watchpoint %s on %s" % (idx, SYMS.fmt(addr)))

    call("run")
    time.sleep(0.2)
    stimulate(a)
    st = wait_stop(float(a.timeout))
    if not st:
        print("no write observed within %ss" % a.timeout)
        call("wpclear")
        call("run")
        return

    lines = call("console", since=seq).get("lines", [])
    hit = [l for l in lines if "watchpoint" in l.lower()]
    for l in hit[-2:]:
        print("  " + l)

    # The console reports the PC of the storing instruction; status reports the
    # NEXT one, because the watchpoint fires after the access completes.
    pc = None
    for l in reversed(hit):
        m = re.search(r"PC=([0-9A-Fa-f]+)", l)
        if m:
            pc = int(m.group(1), 16)
            break
    if pc is None:
        pc = st.get("pc")
        print("  (no PC in console; falling back to status PC - may be off by one insn)")

    regs = {e["name"]: e["value"] for e in call("registers").get("registers", [])}
    print("\nregisters at the write:")
    interesting = ("A", "B", "C", "BC", "DE", "HL", "SP", "X", "Y", "IX", "IY", "EA")
    for k in interesting:
        if k in regs:
            v = regs[k]
            named = SYMS.addr_name(v)
            print("  %-3s = %04X%s" % (k, v, "  <%s>" % named if named else ""))
    print("  (pointer registers usually still hold the structure base and index)")

    print("\ndisassembly (alignment synchronised on the reported PC):")
    print_dasm(sync_dasm(pc, back=hx(a.back), forward=hx(a.forward)), mark=pc)

    call("wpclear")
    if a.snapshot:
        state_pop()
    else:
        call("run")


def cmd_backtrace(a):
    """Heuristically recover the call chain from the stack at a halt."""
    st = call("status")
    if st.get("state") != "stop":
        print("machine is running; halting first")
        call("stop")
        wait_stop(5)
    regs = {e["name"]: e["value"] for e in call("registers").get("registers", [])}
    sp = regs.get("SP") or regs.get("S")
    if sp is None:
        raise SystemExit("no stack pointer register exposed by this CPU")
    depth = hx(a.depth)
    rom_hi = hx(a.rom_top)
    data = bytes.fromhex(call("read", addr=sp, len=depth * 2, space="p")["data"])

    print("PC = %s" % SYMS.fmt(st.get("pc", 0)))
    print("SP = %04X\n" % sp)
    print("stack candidates (a value is a likely return address when the")
    print("instruction ending exactly at it decodes as a call):\n")
    found = 0
    for i in range(0, len(data) - 1):
        lo, hi = data[i], data[i + 1]
        for label, cand in (("le", lo | (hi << 8)), ("be", (lo << 8) | hi)):
            insn = looks_like_return_addr(cand, rom_hi)
            if insn:
                print("  SP+%-3d %s   <- %s (%s)" % (i, SYMS.fmt(cand), insn, label))
                found += 1
    if not found:
        print("  none found - the routine may not have been reached via a call,")
        print("  or the stack has already been unwound past it.")
    else:
        print("\n  Every byte offset is tried, so neighbouring offsets can both")
        print("  match; trust the chain at a consistent stride, and prefer frames")
        print("  whose call target lands in the routine of the frame below.")


def cmd_array(a):
    """Dump an array of structures as a grid, highlighting fields that differ."""
    base, stride, count = hx(a.addr), hx(a.stride), int(a.count)
    total = stride * count
    if total > 0x2000:
        raise SystemExit("refusing to read %d bytes; reduce stride or count" % total)
    call("stop")
    time.sleep(0.1)
    data = bytes.fromhex(call("read", addr=base, len=total, space="p")["data"])
    rows = [data[i * stride:(i + 1) * stride] for i in range(count)]
    varying = [c for c in range(stride) if len({r[c] for r in rows}) > 1]

    print("%s  stride 0x%X  x%d" % (SYMS.fmt(base), stride, count))
    print("columns that differ between entries: %s\n" %
          (" ".join("%02X" % c for c in varying) if varying else "(none - all identical)"))
    header = "      " + " ".join("%02X" % c for c in range(stride))
    print(header)
    print("      " + " ".join(" ^" if c in varying else "  " for c in range(stride)))
    for i, r in enumerate(rows):
        print("[%2d]  %s" % (i, " ".join("%02x" % b for b in r)))
    if not a.no_run:
        call("run")


def trace_pcs(path, dwell, args=None):
    """Trace execution for `dwell` seconds and return the set of PCs seen."""
    if os.path.exists(path):
        os.unlink(path)
    raw("trace %s" % path)
    call("run")
    time.sleep(0.1)
    if args is not None:
        stimulate(args)
    time.sleep(dwell)
    raw("trace off")
    time.sleep(0.2)
    pcs = set()
    if os.path.exists(path):
        for ln in open(path, errors="replace"):
            m = re.match(r"^\s*([0-9A-Fa-f]{2,8}):", ln)
            if m:
                pcs.add(int(m.group(1), 16))
    return pcs


def cmd_codediff(a):
    """Find the code a stimulus runs, by subtracting a control trace from it.

    The complement of `writer`: use this when you have a behaviour but no
    address to watch yet.
    """
    dwell = float(a.dwell)
    ctrl_path, test_path = tmpfile("_ctrl.tr"), tmpfile("_test.tr")
    if a.snapshot:
        call("stop")
        state_push()

    print("control trace (%ss, no stimulus)..." % dwell)
    control = trace_pcs(ctrl_path, dwell)
    print("  %d unique PCs" % len(control))

    print("stimulus trace (%ss, %s)..." % (dwell, a.press or (a.midi and " ".join(a.midi))))
    test = trace_pcs(test_path, dwell, a)
    print("  %d unique PCs" % len(test))

    new = sorted(test - control)
    print("\n%d PC(s) reached only under the stimulus" % len(new))
    if not new:
        print("(try a longer --dwell, or the handler may also run idle)")

    # group into contiguous runs so the output names routines, not addresses
    runs = []
    for pc in new:
        if runs and pc - runs[-1][1] <= a.gap:
            runs[-1][1] = pc
        else:
            runs.append([pc, pc])
    print()
    for lo, hi in runs[:a.max_runs]:
        print("  %s .. %04X   (%d bytes)" % (SYMS.fmt(lo), hi, hi - lo + 1))
    if len(runs) > a.max_runs:
        print("  ... %d more ranges" % (len(runs) - a.max_runs))
    print("\ntraces kept at:\n  %s\n  %s" % (ctrl_path, test_path))

    if a.snapshot:
        state_pop()
    else:
        call("run")


# ---------------------------------------------------------------------------
# MIDI: a much richer stimulus channel than button presses
# ---------------------------------------------------------------------------

def varlen(n):
    """MIDI variable-length quantity."""
    out = bytearray([n & 0x7F])
    n >>= 7
    while n:
        out.insert(0, (n & 0x7F) | 0x80)
        n >>= 7
    return bytes(out)


def build_smf(messages, gap_ticks=240, tpqn=480, tempo=500000):
    """Minimal type-0 Standard MIDI File containing `messages` in order.

    MAME's midiin image device accepts .mid (an SMF) or .syx (a raw SysEx
    dump), so this is the general route for injecting arbitrary MIDI.
    """
    track = b"\x00\xff\x51\x03" + struct.pack(">I", tempo)[1:]
    for i, msg in enumerate(messages):
        track += varlen(0 if i == 0 else gap_ticks) + bytes(msg)
    track += b"\x00\xff\x2f\x00"
    return (b"MThd" + struct.pack(">IHHH", 6, 0, 1, tpqn) +
            b"MTrk" + struct.pack(">I", len(track)) + track)


def find_midi_in(explicit=None):
    if explicit:
        return explicit
    for img in call("images").get("images", []):
        if img.get("type") == "midiin":
            return img["tag"]
    raise SystemExit("no midiin image device on this machine (see `images`)")


def cmd_images(a):
    for img in call("images").get("images", []):
        print("%-34s %-10s %s" % (img["tag"], img.get("type", ""),
                                  img.get("filename") or "(empty)"))


def send_midi(specs, device=None, quiet=False):
    """Deliver raw MIDI messages, given as hex strings like '90 3C 64'."""
    msgs = [bytes(int(b, 16) for b in s.replace(",", " ").split()) for s in specs]
    if not msgs:
        return []
    dev = find_midi_in(device)
    sysex_only = all(m and m[0] == 0xF0 for m in msgs)
    path = tmpfile(".syx" if sysex_only else ".mid")
    with open(path, "wb") as fh:
        fh.write(b"".join(msgs) if sysex_only else build_smf(msgs))
    call("run")
    call("image_load", device=dev, file=path)
    if not quiet:
        print("sent %d MIDI message(s) to %s" % (len(msgs), dev))
        for m in msgs:
            print("  " + " ".join("%02X" % b for b in m))
    return msgs


def stimulate(a):
    """Apply whatever stimulus a command was given: a control, MIDI, or both.

    MIDI reaches far more of a machine's behaviour than its front panel, so
    every investigative command accepts it as an alternative trigger.
    """
    if getattr(a, "press", None):
        press(a.press)
    if getattr(a, "midi", None):
        send_midi(a.midi, getattr(a, "midi_device", None), quiet=True)


def cmd_midi(a):
    """Send MIDI to the machine by loading a generated file into its MIDI in."""
    msgs = []
    for spec in a.message or []:
        msgs.append(bytes(int(b, 16) for b in spec.replace(",", " ").split()))
    if a.note is not None:
        n, v, ch = int(a.note, 0), int(a.velocity, 0), int(a.channel, 0)
        msgs.append(bytes([0x90 | (ch & 15), n & 127, v & 127]))
        msgs.append(bytes([0x80 | (ch & 15), n & 127, 0]))
    if not msgs:
        raise SystemExit("nothing to send: give raw messages or --note")

    dev = find_midi_in(a.device)
    sysex_only = all(m and m[0] == 0xF0 for m in msgs)
    path = tmpfile(".syx" if sysex_only else ".mid")
    with open(path, "wb") as fh:
        fh.write(b"".join(msgs) if sysex_only else build_smf(msgs))

    call("run")
    call("image_load", device=dev, file=path)
    print("sent %d message(s) to %s via %s" %
          (len(msgs), dev, os.path.basename(path)))
    for m in msgs:
        print("  " + " ".join("%02X" % b for b in m))
    # midiin schedules its sequence at max(now, 10s of machine time), so a
    # freshly booted machine will not see the events immediately
    print("\n(playback is scheduled by the device; allow a moment, and note it\n"
          " does not start before 10s of machine time)")


# ---------------------------------------------------------------------------

def main():
    if "--serve-relay" in sys.argv:
        return relay_main()

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--symbols", action="append", metavar="FILE",
                   help="disassembly listing or symbol file; addresses are then "
                        "reported by name. Defaults to $MAME_SYMBOLS.")
    p.add_argument("--no-version-check", action="store_true",
                   help="skip the plugin version comparison")
    sub = p.add_subparsers(dest="which", required=True)

    def add(name, fn, **kw):
        s = sub.add_parser(name, **kw)
        s.set_defaults(fn=fn)
        return s

    s = add("discover", cmd_discover, help="ask the machine what it is")
    s.add_argument("--map-lines", type=int, default=40)

    add("status", cmd_status, help="running or halted, and the PC")

    s = add("regs", cmd_regs, help="CPU registers")
    s.add_argument("--cpu")

    s = add("read", cmd_read, help="hex+ascii dump (side-effect free)")
    s.add_argument("addr")
    s.add_argument("len", nargs="?", default="40")
    s.add_argument("--space", default="p")
    s.add_argument("--cpu")

    s = add("write", cmd_write, help="write hex bytes")
    s.add_argument("addr")
    s.add_argument("data")
    s.add_argument("--space", default="p")
    s.add_argument("--cpu")

    s = add("dasm", cmd_dasm, help="alignment-synchronised disassembly")
    s.add_argument("addr")
    s.add_argument("len", nargs="?", default="40")
    s.add_argument("--back", default="30")

    for kind in ("step", "over", "out"):
        s = add(kind, cmd_step, help="%s one or more instructions" % kind)
        s.add_argument("count", nargs="?", default="1")
        s.set_defaults(kind=kind)

    s = add("run", cmd_run, help="resume, optionally waiting for a halt")
    s.add_argument("--addr")
    s.add_argument("--timeout", default="10")
    s.add_argument("--wait", action="store_true", default=True)
    s.add_argument("--no-wait", dest="wait", action="store_false")

    add("stop", cmd_stop, help="halt the machine")

    s = add("bp", cmd_bp, help="breakpoints")
    s.add_argument("action", choices=["set", "clear", "list"])
    s.add_argument("addr", nargs="?")
    s.add_argument("--index", type=int)
    s.add_argument("--condition")

    s = add("wp", cmd_wp, help="watchpoints")
    s.add_argument("action", choices=["set", "clear", "list"])
    s.add_argument("addr", nargs="?")
    s.add_argument("len", nargs="?", default="1")
    s.add_argument("--type", default="w", choices=["r", "w", "rw"])
    s.add_argument("--index", type=int)
    s.add_argument("--space", default="program")

    s = add("inputs", cmd_inputs, help="list input ports and fields")
    s.add_argument("filter", nargs="?")

    s = add("press", cmd_press, help="press a control: :PORT:FIELD")
    s.add_argument("press")
    s.add_argument("--hold", default="0.4")

    s = add("eval", cmd_eval, help="evaluate a debugger expression")
    s.add_argument("expression")
    s.add_argument("--cpu")

    s = add("cmd", cmd_cmd, help="raw debugger command (numbers are HEX)")
    s.add_argument("text")

    #"probe")
    s = add("probe", cmd_probe, help="controlled diff to locate a variable")
    s.add_argument("addr")
    s.add_argument("len")
    s.add_argument("--press")
    s.add_argument("--midi", nargs="*", metavar="HEX",
                   help='MIDI stimulus, e.g. --midi "90 3C 64" "80 3C 00"')
    s.add_argument("--dwell", default="1.0")
    s.add_argument("--snapshot", action="store_true",
                   help="save state first and restore after, so the experiment "
                        "cannot permanently alter NVRAM")

    #"writer")
    s = add("writer", cmd_writer, help="find and disassemble the code writing an address")
    s.add_argument("addr")
    s.add_argument("len", nargs="?", default="1")
    s.add_argument("--press")
    s.add_argument("--midi", nargs="*", metavar="HEX")
    s.add_argument("--space", default="program")
    s.add_argument("--timeout", default="10")
    s.add_argument("--back", default="30")
    s.add_argument("--forward", default="40")
    s.add_argument("--snapshot", action="store_true")

    s = add("backtrace", cmd_backtrace, help="recover the call chain at a halt")
    s.add_argument("--depth", default="10", help="stack words to inspect (hex)")
    s.add_argument("--rom-top", default="7FFF", help="highest plausible code address")

    s = add("array", cmd_array, help="dump an array of structures as a grid")
    s.add_argument("addr")
    s.add_argument("stride")
    s.add_argument("count", type=int)
    s.add_argument("--no-run", action="store_true", help="leave the machine halted")

    #"codediff")
    s = add("codediff", cmd_codediff,
            help="find code a stimulus runs, by subtracting a control trace")
    s.add_argument("--press")
    s.add_argument("--midi", nargs="*", metavar="HEX")
    s.add_argument("--dwell", default="1.0")
    s.add_argument("--gap", type=int, default=8,
                   help="bytes of slack when grouping PCs into ranges")
    s.add_argument("--max-runs", type=int, default=40)
    s.add_argument("--snapshot", action="store_true")

    add("images", cmd_images, help="list image devices (MIDI in, carts, disks)")

    s = add("midi", cmd_midi, help="send MIDI to the machine")
    s.add_argument("message", nargs="*", help='raw hex, e.g. "90 3C 64"')
    s.add_argument("--note", help="convenience: note number to play")
    s.add_argument("--velocity", default="100")
    s.add_argument("--channel", default="0")
    s.add_argument("--device", help="midiin image tag (auto-detected otherwise)")

    a = p.parse_args()
    load_symbol_args(a.symbols)
    try:
        if not a.no_version_check and a.which != "images":
            got = call("ping").get("version")
            if got and got != WANT_PLUGIN:
                print("WARNING: plugin version %s, this client expects %s.\n"
                      "         Restart MAME to reload init.lua if you have "
                      "changed it." % (got, WANT_PLUGIN), file=sys.stderr)
        a.fn(a)
    except Down as exc:
        print("MAME UNREACHABLE\n%s" % exc, file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
