#!/usr/bin/env python3
"""Name the Windows C runtime's math functions by what they compute.

The game's code calls the CRT's sin, pow, fmodf, ... directly. They have no
names, and their call graphs (shared error handlers, no strings) don't tell
them apart. Their translated copies don't work well either: some use x87, some
pick an FMA or SSE2 variant through a pointer that CRT start-up would have set,
and their error path asks a CRT start-up global whether a _matherr handler is
installed (uninitialized, the answer is a garbage pointer).

recomp/crt_probe.c runs each candidate on fixed inputs, translated, in a child
process per input, next to native libm on the same inputs. A candidate is named
when all its completed inputs agree with one libm function (within a few ulp:
the two libraries round differently) and with no other. The result goes to
<work>/bind/crt_map.json; bridge.py turns it into native calls.

    .venv/bin/python -I recomp/crt_bind.py [--work DIR] [--jobs N]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MIN_AGREE = 10
ULP = {"d": 8, "f": 4}
SIG = {1: ["{t}"], 2: ["{t}", "{t}"], 3: ["{t}", "s32"], 4: ["{t}", "ptr"]}


def ordered(bits: int, mode: str) -> int:
    """IEEE bits -> an integer that orders like the value (for ulp distance)."""
    if mode == "f":
        bits &= 0xFFFFFFFF
        return bits if bits < 0x80000000 else 0x80000000 - bits
    return bits if bits < 1 << 63 else (1 << 63) - bits


def is_nan(bits: int, mode: str) -> bool:
    if mode == "f":
        return (bits & 0x7F800000) == 0x7F800000 and bits & 0x7FFFFF
    return (bits & 0x7FF0000000000000) == 0x7FF0000000000000 and bits & 0xFFFFFFFFFFFFF


def close(a: int, b: int, mode: str) -> bool:
    if is_nan(a, mode) or is_nan(b, mode):
        return bool(is_nan(a, mode) and is_nan(b, mode))
    return abs(ordered(a, mode) - ordered(b, mode)) <= ULP[mode]


def candidate_value(cell: str, kind: int) -> tuple[int, int] | None:
    """A probe cell 'r_exp|r_ptr:stored' -> (result, stored part) for a ref kind."""
    r, st = cell.split(":")
    r_exp, r_ptr = r.split("|")
    if kind == 4:
        return int(r_ptr, 16), int(st, 16)
    return int(r_exp, 16), 0


def ref_value(cell: str, kind: int) -> tuple[int, int]:
    if kind == 4:
        a, b = cell.split(":")
        return int(a, 16), int(b, 16)
    return int(cell, 16), 0


def match(rows: list[dict]) -> dict[int, dict]:
    refs = [r for r in rows if "ref" in r]
    cands: dict[int, dict[str, list]] = {}
    for r in rows:
        if "rva" in r:
            cands.setdefault(int(r["rva"], 16), {})[r["mode"]] = r["out"]
    out = {}
    for rva, by_mode in cands.items():
        hits = []
        for ref in refs:
            outs = by_mode.get(ref["mode"])
            if not outs:
                continue
            agree = 0
            for c, rc in zip(outs, ref["out"]):
                if c is None:
                    continue
                v, st = candidate_value(c, ref["kind"])
                rv, rst = ref_value(rc, ref["kind"])
                if not close(v, rv, ref["mode"]) or (ref["kind"] == 4 and not close(st, rst, ref["mode"])):
                    agree = -1
                    break
                agree += 1
            if agree >= MIN_AGREE:
                hits.append((agree, ref))
        if len(hits) == 1:
            agree, ref = hits[0]
            t = "f64" if ref["mode"] == "d" else "f32"
            out[rva] = {"symbol": "_" + ref["ref"], "ret": t, "params": [p.format(t=t) for p in SIG[ref["kind"]]],
                        "agreeing_inputs": agree}
        elif hits:
            out[rva] = {"ambiguous": sorted(h[1]["ref"] for h in hits)}
    return out


def candidates(work: Path) -> list[int]:
    """Unbound game call targets in .text past the generated code: the runtime
    and the C runtime. Bound ones would only test native code against itself."""
    rm = json.loads((work / "bind" / "runtime_map.json").read_text())
    start = int(rm.get("generated_code_end", "0x0"), 16)
    base = 0x180000000
    return sorted(int(e["va"], 16) - base for e in rm["unnamed_top"] if int(e["va"], 16) >= start)


def run_probe(probe: Path, dll: Path, rvas: list[int]) -> list[dict]:
    r = subprocess.run([str(probe), str(dll)], input="".join(f"{v:#x}\n" for v in rvas),
                       capture_output=True, text=True, env={**os.environ, "RC_GAME_DLL": "/nonexistent"})
    return [json.loads(line) for line in r.stdout.splitlines() if line.startswith("{")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", type=Path)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    a = ap.parse_args()
    sys.path.insert(0, str(REPO / "recomp"))
    from bind_runtime import load_env
    work = a.work or Path(load_env(REPO / ".work.conf")["SYBERIA_WORK"])
    out_dir = work / "recomp"
    probe, dll = out_dir / "crt_probe", work / "game" / "GameAssembly.dll"
    lib = out_dir / "libgame_recomp.dylib"
    if not lib.exists():
        print("error: build the game library first (recomp/build_game.sh)", file=sys.stderr)
        return 1
    subprocess.run(["clang", "-O1", "-Wall", "-I", str(REPO / "recomp/runtime"), str(REPO / "recomp/crt_probe.c"),
                    f"-L{out_dir}", "-lgame_recomp", f"-Wl,-rpath,{out_dir}", "-o", str(probe)], check=True)
    rvas = candidates(work)
    print(f"==> probing {len(rvas)} unbound runtime call targets ({a.jobs} jobs)", flush=True)
    chunks = [rvas[i::a.jobs] for i in range(a.jobs)]
    rows: list[dict] = []
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        for i, part in enumerate(ex.map(lambda c: run_probe(probe, dll, c), chunks)):
            rows += part if i == 0 else [r for r in part if "rva" in r]
    found = match(rows)
    named = {f"{0x180000000 + k:#x}": v for k, v in sorted(found.items()) if "symbol" in v}
    amb = {f"{0x180000000 + k:#x}": v for k, v in sorted(found.items()) if "ambiguous" in v}
    (work / "bind" / "crt_map.json").write_text(json.dumps({"named": named, "ambiguous": amb}, indent=1))
    print(f"    named {len(named)}, ambiguous {len(amb)}")
    for va, v in named.items():
        print(f"      {va}  {v['symbol'][1:]}({', '.join(v['params'])}) -> {v['ret']}  [{v['agreeing_inputs']} inputs]")
    for va, v in amb.items():
        print(f"      {va}  ambiguous: {', '.join(v['ambiguous'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
