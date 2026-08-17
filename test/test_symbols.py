#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# copyright-holders: ajxs
"""Tests for mamectl's symbol parsing.

Format handling is deliberately assembler-agnostic: an asl symbol table is the
primary source, with fallbacks for a listing body and for plain symbol files.
Adding another assembler (dasm, for instance) means adding one handler, and
these tests are the contract it has to meet.
"""
import importlib.util
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "mamectl", os.path.join(HERE, "..", "skill", "mamectl.py"))
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

failures = []


def check(label, cond, detail=""):
    print("[%s] %s%s" % ("PASS" if cond else "FAIL", label,
                         "  -- " + str(detail) if detail and not cond else ""))
    if not cond:
        failures.append(label)


def load(text, suffix=".lst"):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    syms = mc.Symbols()
    n = syms.load(path)
    os.unlink(path)
    return syms, n


# --- asl symbol table -------------------------------------------------------

ASL_SYMTAB = """\
 1234/0000 :                            some_label:
  Symbol Table (* = unused):
  --------------------------

 MAIN_LOOP_4354 :              4354 C |  BUTTON_PATCH_5 :                28 - |
*INTSR_INTST :                   28 C | *ARCHITECTURE :   "x86_64-linux" - |
 PORTAMENTO_TIME_8004 :        8004 - |  RESET_00C0 :                   0C0 C |
"""

syms, n = load(ASL_SYMTAB)
check("asl symtab detected", syms.format == "asl-symtab", syms.format)
check("parses code symbol", syms.exact(0x4354) == "MAIN_LOOP_4354", syms.exact(0x4354))
check("parses untyped symbol", syms.exact(0x8004) == "PORTAMENTO_TIME_8004")
check("skips non-numeric values", "ARCHITECTURE" not in syms.by_addr.values())
check("code symbol beats a constant at the same address",
      syms.exact(0x28) == "INTSR_INTST", syms.exact(0x28))
check("records code typing", 0x4354 in syms.code and 0x8004 not in syms.code)

# a value below the floor is a number, even where a code symbol exists
check("addr_name ignores small values", syms.addr_name(0x28) is None, syms.addr_name(0x28))
check("addr_name names real addresses", syms.addr_name(0x8004) == "PORTAMENTO_TIME_8004")
check("fmt names low code addresses", "RESET_00C0" in syms.fmt(0xC0), syms.fmt(0xC0))
check("fmt gives offsets", syms.fmt(0x4358) == "4358 <MAIN_LOOP_4354+0x4>", syms.fmt(0x4358))

# --- capitalisation is cosmetic and must never be load-bearing --------------

CASED = ASL_SYMTAB + "\n; mentions main_loop_4354 and Portamento_Time_8004 in source\n"
syms2, _ = load(CASED)
check("restores original casing when the file shows it",
      syms2.exact(0x4354) == "main_loop_4354", syms2.exact(0x4354))
check("leaves names uppercase when it cannot",
      syms.exact(0x4354) == "MAIN_LOOP_4354", syms.exact(0x4354))

# --- asl listing body (symbol table suppressed) -----------------------------

ASL_LISTING = "\n".join(
    [" %4d/%04X :                            label_%d:" % (i, 0x2000 + i * 4, i)
     for i in range(30)] +
    [" 999/2100 : B8                             RET"])
syms3, n3 = load(ASL_LISTING)
check("falls back to listing body", syms3.format == "asl-listing", syms3.format)
check("listing body yields labels", syms3.exact(0x2000) == "label_0", syms3.exact(0x2000))
check("listing body ignores instructions", syms3.exact(0x2100) is None)

# --- generic symbol files ---------------------------------------------------

for label, body, addr, name in (
        ("addr-first", "4354 main_loop\n8004 porta_time\n", 0x4354, "main_loop"),
        ("name-first", "main_loop 4354\nporta_time 8004\n", 0x4354, "main_loop"),
        ("EQU style", "main_loop: EQU 4354h\nporta_time: EQU 8004h\n", 0x4354, "main_loop")):
    s, cnt = load(body, ".sym")
    check("generic %s" % label, s.exact(addr) == name and s.format == "generic",
          "%s / %s" % (s.exact(addr), s.format))

# --- robustness -------------------------------------------------------------

s, cnt = load("", ".sym")
check("empty file is harmless", cnt == 0 and not s)
s, cnt = load("total nonsense !!! ???\n@@@@\n", ".sym")
check("garbage yields nothing rather than crashing", cnt == 0, cnt)
check("lookup on empty table is safe", mc.Symbols().fmt(0x1234) == "1234")

print()
if failures:
    print("FAILED (%d): %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("All symbol checks passed.")
