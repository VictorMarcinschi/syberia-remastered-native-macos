#!/usr/bin/env python3
"""ABI bridge for internal calls (icalls): typed guest -> host thunks.

Game code reaches the engine's (and the runtime's) internal calls by name:

    fn = il2cpp_codegen_resolve_icall("UnityEngine.Transform::get_position_Injected(UnityEngine.Vector3&)");
    fn(self, &ret);          // Windows x64 convention, from translated code

The native resolver returns an arm64 function, so the bridge routes the
resolver to rc_codegen_resolve_icall (recomp/runtime/rc_il2cpp.cpp), which
hands translated code a host stub instead. The stub runs a thunk generated
here for the icall's signature: it reads the Windows arguments by position and
calls the native function through a typed pointer, so clang does the AAPCS64
side, as for the runtime thunks in bridge.py.

The signatures come from the game's own metadata: `boot_game --icalls` starts
the native runtime on it and writes every InternalCall method with the shape
of its C signature (<work>/bind/icalls.jsonl). The C shape is the one IL2CPP
gives an icall: `this` first for instance methods, reference types, byrefs and
pointers as pointers, enums as their underlying integer, value types by value.

MSVC passes and returns a value type in a register only when its size is 1,
2, 4 or 8 bytes; otherwise the caller passes a pointer to a copy, and a
returned one goes through a hidden pointer in the first argument position.

    .venv/bin/python -I recomp/icalls.py [--work DIR]
writes <work>/native/rc_icalls.c (an empty table if there is no dump yet).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "recomp"))

ARG_REGS = [1, 2, 8, 9]   # rcx rdx r8 r9
CT = {"void": "void", "bool": "_Bool", "ptr": "void*", "f32": "float", "f64": "double",
      "u8": "uint8_t", "s8": "int8_t", "u16": "uint16_t", "s16": "int16_t",
      "u32": "uint32_t", "s32": "int32_t", "u64": "uint64_t", "s64": "int64_t",
      "fnptr": "void*"}   # fnptr: a guest function pointer handed to native code (P/Invoke callbacks)
SIZE = {"bool": 1, "ptr": 8, "fnptr": 8, "f32": 4, "f64": 8, "u8": 1, "s8": 1, "u16": 2, "s16": 2,
        "u32": 4, "s32": 4, "u64": 8, "s64": 8}


def key(name: str) -> str:
    """The game's strings write nested types as Outer/Inner and generic types
    as List`1<T>, the runtime's type names as Outer.Inner and List<T>; compare
    in the runtime's form (rc_il2cpp.cpp normalizes the same way)."""
    return re.sub(r"`[0-9]+", "", name.replace("/", "."))


class Gen:
    def __init__(self):
        self.structs: dict[str, str] = {}     # canonical json -> C name
        self.struct_defs: list[str] = []
        self.thunks: dict[str, str] = {}      # signature json -> thunk name
        self.thunk_defs: list[str] = []
        self.fallback_structs = 0

    def ctype(self, t) -> str:
        if isinstance(t, str):
            return CT[t]
        k = json.dumps(t, sort_keys=True)
        if k in self.structs:
            return self.structs[k]
        name = f"S{len(self.structs)}"
        self.structs[k] = name
        size, fields = t["size"], sorted(t["fields"], key=lambda f: f[0])
        members, pos, ok = [], 0, True
        for i, (off, ft) in enumerate(fields):
            fsize = ft["size"] if isinstance(ft, dict) else SIZE[ft]
            if off < pos or off + fsize > size:
                ok = False   # overlapping fields (explicit layout)
                break
            if off > pos:
                members.append(f"unsigned char pad{i}[{off - pos}];")
            members.append(f"{self.ctype(ft)} f{i};")
            pos = off + fsize
        if ok and pos < size:
            members.append(f"unsigned char tail[{size - pos}];")
        if not ok or not fields:
            self.fallback_structs += 1
            members = [f"unsigned char b[{size}];"]
        self.struct_defs.append(
            f"typedef struct {name} {{ {' '.join(members)} }} {name};\n"
            f"_Static_assert(sizeof({name}) == {size}, \"{t['struct'][:60]}\");")
        return name

    @staticmethod
    def in_reg(t) -> bool:
        return not isinstance(t, dict) or t["size"] in (1, 2, 4, 8)

    def thunk(self, ret, params: list) -> str:
        k = json.dumps([ret, params], sort_keys=True)
        if k in self.thunks:
            return self.thunks[k]
        name = f"T{len(self.thunks)}"
        self.thunks[k] = name
        body, args = [], []
        pos = 0
        hidden = isinstance(ret, dict) and not self.in_reg(ret)
        if hidden:
            body.append("u64 hidden = c->r[1];")
            pos = 1

        def raw(p):
            return f"c->r[{ARG_REGS[p]}]" if p < 4 else f"R64(sp+{8 + 8 * p:#x})"

        for i, t in enumerate(params):
            p = pos + i
            if t in ("f32", "f64"):
                lane = "f[0]" if t == "f32" else "g[0]"
                args.append(f"c->x[{p}].{lane}" if p < 4 else f"rc_{t}_at(sp+{8 + 8 * p:#x})")
            elif isinstance(t, dict):
                ct = self.ctype(t)
                if self.in_reg(t):
                    body.append(f"{ct} a{i}; {{ u64 v = {raw(p)}; memcpy(&a{i}, &v, sizeof a{i}); }}")
                else:
                    body.append(f"{ct} a{i}; memcpy(&a{i}, (const void*)(uintptr_t){raw(p)}, sizeof a{i});")
                args.append(f"a{i}")
            elif t == "ptr":
                args.append(f"(void*)(uintptr_t){raw(p)}")
            elif t == "fnptr":   # native code calls it: a host trampoline runs the guest function
                args.append(f"(void*)(uintptr_t)rc_tramp_for({raw(p)})")
            elif t == "bool":
                args.append(f"(_Bool)(uint8_t){raw(p)}")
            else:
                args.append(f"({CT[t]}){raw(p)}")
        proto = f"{self.ctype(ret)} (*)({', '.join(self.ctype(t) for t in params) or 'void'})"
        call = f"(({proto})fn)({', '.join(args)})"
        if ret == "void":
            body.append(f"{call};")
        elif ret in ("f32", "f64"):
            body.append(f"{CT[ret]} r = {call}; c->x[0] = (X128){{{{0}}}}; c->x[0].{'f' if ret == 'f32' else 'g'}[0] = r;")
        elif isinstance(ret, dict):
            ct = self.ctype(ret)
            if hidden:
                body.append(f"{ct} r = {call}; memcpy((void*)(uintptr_t)hidden, &r, sizeof r); c->r[0] = hidden;")
            else:
                body.append(f"{ct} r = {call}; u64 v = 0; memcpy(&v, &r, sizeof r); c->r[0] = v;")
        elif ret == "ptr":
            body.append(f"c->r[0] = (u64)(uintptr_t){call};")
        else:
            body.append(f"c->r[0] = (u64){call};")
        self.thunk_defs.append(f"static void {name}(Ctx *c, void *fn) {{ u64 sp = c->r[4]; (void)sp; {' '.join(body)} }}")
        return name


def generate(dump: Path | None, out: Path, game_names: set[str] | None = None) -> dict:
    g = Gen()
    table: dict[str, str] = {}
    stats = {"icalls": 0, "thunks": 0, "conflicts": 0, "generic_skipped": 0}
    if dump and dump.exists():
        for line in dump.read_text().splitlines():
            m = json.loads(line)
            if m["ret"] is None:
                stats["generic_skipped"] += 1
                continue
            params = ([] if m["static"] else ["ptr"]) + m["params"]
            t = g.thunk(m["ret"], params)
            k = key(m["name"])
            if k in table and table[k] != t:
                stats["conflicts"] += 1
                continue
            table[k] = t
    stats["icalls"] = len(table)
    stats["thunks"] = len(g.thunks)
    stats["fallback_structs"] = g.fallback_structs
    if game_names is not None:
        miss = sorted(n for n in game_names if key(n) not in table)
        stats["game_icall_names"] = len(game_names)
        stats["game_icall_names_without_thunk"] = len(miss)
        stats["missing_examples"] = miss[:10]
    rows = sorted(table.items(), key=lambda kv: kv[0].encode())
    src = ["// Generated by recomp/icalls.py from the game's metadata. Do not edit.",
           '#include "recomp.h"', "#include <string.h>", "#include <stdint.h>", ""]
    src += g.struct_defs + [""] + g.thunk_defs + [""]
    src.append("typedef void (*rc_icall_thunk)(Ctx *c, void *fn);")
    src.append("typedef struct { const char *name; rc_icall_thunk thunk; } rc_icall_row;")
    src.append(f"const unsigned rc_icall_count = {len(rows)};")
    src.append("const rc_icall_row rc_icall_table[] = {")
    for k, t in rows:
        src.append(f"  {{{json.dumps(k)}, {t}}},")
    src.append('  {"", 0}')
    src.append("};")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(src) + "\n")
    return stats


def game_icall_names(dll: Path) -> set[str]:
    """The icall names the game's code passes to the resolver: its strings of
    the form Namespace.Type::Method(Param,...)."""
    data = dll.read_bytes()
    pat = re.compile(rb"([A-Za-z_][A-Za-z0-9_.]*(?:/[A-Za-z0-9_]+)*::[A-Za-z0-9_.]+\([A-Za-z0-9_.,&/\[\]*<>` ]*\))\x00")
    return {m.group(1).decode() for m in pat.finditer(data)}


def main():
    from bind_runtime import load_env
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work")
    ap.add_argument("--dump", help="signature dump to read (tests); default <work>/bind/icalls.jsonl")
    ap.add_argument("--out", help="C file to write (tests); default <work>/native/rc_icalls.c")
    a = ap.parse_args()
    if a.dump and a.out:
        print(json.dumps(generate(Path(a.dump), Path(a.out))))
        return
    work = Path(a.work) if a.work else Path(load_env(REPO / ".work.conf")["SYBERIA_WORK"])
    dump = work / "bind" / "icalls.jsonl"
    names = game_icall_names(work / "game" / "GameAssembly.dll") if dump.exists() else None
    stats = generate(dump, work / "native" / "rc_icalls.c", names)
    print(json.dumps(stats, indent=1))
    print(f"wrote {work / 'native' / 'rc_icalls.c'}")


if __name__ == "__main__":
    main()
