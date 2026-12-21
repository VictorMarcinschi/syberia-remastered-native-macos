#!/usr/bin/env python3
"""Unit test of recomp/crt_bind.py's matching on synthetic probe rows (no game
files needed): ulp tolerance, NaN, failed runs, modf's stored part, wrong
functions rejected, and identical references reported as ambiguous."""
import math
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from crt_bind import match  # noqa: E402

IN1 = [0.3, 0.7, 0.1, 0.55, 0.9, 1.5, 2.25, 3.7, 10.5, 0.01, 100.0, -0.4, -2.5, 2.5, -0.5, 0.5, -1.75, 1e-5, 7.0, -3.3]


def b(v: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", v))[0]


def ref(name, fn, kind=1):
    if kind == 4:
        out = [f"{b(fn(x)[0]):x}:{b(fn(x)[1]):x}" for x in IN1]
    else:
        out = [f"{b(fn(x)):x}" for x in IN1]
    return {"ref": name, "mode": "d", "kind": kind, "out": out}


def nan_safe(f):
    def g(x):
        try:
            return f(x)
        except ValueError:
            return math.nan
    return g


def cand(rva, fn, ulps=0, fail=(), kind=1):
    cells = []
    for i, x in enumerate(IN1):
        if i in fail:
            cells.append(None)
            continue
        if kind == 4:
            r, part = fn(x)
            cells.append(f"0|{b(r):x}:{b(part):x}")
        else:
            v = b(fn(x)) + ulps
            cells.append(f"{v:x}|{v:x}:0")
    return {"rva": hex(rva), "mode": "d", "out": cells}


rows = [ref("sin", math.sin), ref("cos", math.cos), ref("log", nan_safe(math.log)),
        ref("fabs", abs), ref("fabs_again", abs), ref("modf", lambda x: (math.modf(x)[0], math.modf(x)[1]), 4)]
rows += [cand(0x100, math.sin, ulps=2),                       # within tolerance
         cand(0x200, math.cos, fail=range(0, 8)),              # 12 of 20 completed: still enough
         cand(0x300, math.cos, fail=range(0, 12)),             # 8 completed: too few
         cand(0x400, lambda x: math.sin(x) * 1.001),           # wrong function
         cand(0x500, nan_safe(math.log)),                      # NaN for negative inputs on both sides
         cand(0x600, abs),                                     # two identical references
         cand(0x700, lambda x: (math.modf(x)[0], math.modf(x)[1]), kind=4)]
got = match(rows)
expect = {0x100: "_sin", 0x200: "_cos", 0x500: "_log", 0x700: "_modf"}
ok = True
for rva, sym in expect.items():
    if got.get(rva, {}).get("symbol") != sym:
        print(f"FAIL {rva:#x}: expected {sym}, got {got.get(rva)}"); ok = False
for rva in (0x300, 0x400):
    if rva in got:
        print(f"FAIL {rva:#x}: expected no match, got {got[rva]}"); ok = False
if got.get(0x600, {}).get("ambiguous") != ["fabs", "fabs_again"]:
    print(f"FAIL 0x600: expected ambiguous, got {got.get(0x600)}"); ok = False
print("crt matching:", "ok" if ok else "FAILED")
sys.exit(0 if ok else 1)
