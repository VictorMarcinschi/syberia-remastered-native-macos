#!/usr/bin/env python3
"""C prototypes for the runtime functions that bind_runtime.py matched, read
from the DWARF debug info of the native runtime built in stage 3, plus the
ABI class of every parameter and return value (what the Win64 -> AAPCS64
bridge has to do for each).

Input:  <work>/bind/runtime_map.json, <work>/libil2cpp/GameAssembly.dylib
Output: <work>/bind/prototypes.json

    .venv/bin/python -I recomp/prototypes.py
"""
from __future__ import annotations

import collections
import concurrent.futures as cf
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = shlex.split(v)[0] if v else ""
    return env


DWARFDUMP = subprocess.run(["xcrun", "-f", "llvm-dwarfdump"], capture_output=True, text=True).stdout.strip()
DIE = re.compile(r"^(0x[0-9a-f]+):(\s+)(DW_TAG_\w+|NULL)")
ATTR = re.compile(r"^\s+(DW_AT_\w+)\s+\((.*)\)$")
REF = re.compile(r"^(0x[0-9a-f]+)(?: \"(.*)\")?$")


def parse_dies(text: str) -> list[dict]:
    """llvm-dwarfdump output -> DIEs with attributes, depth and children."""
    out, stack = [], []
    cur = None
    for line in text.splitlines():
        m = DIE.match(line)
        if m:
            depth = len(m.group(2))
            if m.group(3) == "NULL":
                cur = None
                continue
            cur = {"off": int(m.group(1), 16), "tag": m.group(3), "depth": depth, "at": {}, "kids": []}
            while stack and stack[-1]["depth"] >= depth:
                stack.pop()
            if stack:
                stack[-1]["kids"].append(cur)
            else:
                out.append(cur)
            stack.append(cur)
            continue
        if cur is not None:
            m = ATTR.match(line)
            if m:
                cur["at"][m.group(1)] = m.group(2)
    return out


def sval(v: str | None) -> str | None:
    if v is None:
        return None
    return v[1:-1] if v.startswith('"') and v.endswith('"') else v


def ref(v: str | None) -> tuple[int | None, str | None]:
    if not v:
        return None, None
    m = REF.match(v)
    return (int(m.group(1), 16), m.group(2)) if m else (None, None)


class Dwarf:
    def __init__(self, path: Path):
        self.path = str(path)
        self.cache: dict[int, dict] = {}

    def find(self, names: list[str]) -> list[dict]:
        out = []
        for i in range(0, len(names), 150):
            args = [DWARFDUMP, "-c"] + [f"--find={n}" for n in names[i:i + 150]] + [self.path]
            r = subprocess.run(args, capture_output=True, text=True, errors="replace")
            out += parse_dies(r.stdout)
        return out

    def at(self, offs: set[int]) -> None:
        """Fetch DIEs (with children) by offset into the cache, in parallel."""
        todo = [o for o in offs if o is not None and o not in self.cache]

        def one(o):
            r = subprocess.run([DWARFDUMP, f"--debug-info={o:#x}", "-c", self.path],
                               capture_output=True, text=True, errors="replace")
            d = parse_dies(r.stdout)
            return o, (d[0] if d else None)

        with cf.ThreadPoolExecutor(max_workers=12) as ex:
            for o, d in ex.map(one, todo):
                self.cache[o] = d


# ---------------------------------------------------------------- ABI classes
INT_SIZES = {"bool": 1, "char": 1, "signed char": 1, "unsigned char": 1, "char16_t": 2, "wchar_t": 4,
             "short": 2, "unsigned short": 2, "int": 4, "unsigned int": 4, "long": 8, "unsigned long": 8,
             "long long": 8, "unsigned long long": 8, "__int128": 16}


def classify_type(dw: Dwarf, off: int | None, name: str | None, depth: int = 0) -> dict:
    """{type, cls, size}; cls is void, int, ptr, f32, f64, or rec (record by value)."""
    if off is None:
        return {"type": "void", "cls": "void", "size": 0}
    t = (name or "").strip()
    if t.endswith("*") or t.endswith("&") or t.endswith("&&") or "(*)" in t:
        return {"type": t, "cls": "ptr", "size": 8}
    bare = re.sub(r"\b(const|volatile)\b", "", t).strip()
    if bare in INT_SIZES:
        return {"type": t, "cls": "int", "size": INT_SIZES[bare]}
    if bare == "float":
        return {"type": t, "cls": "f32", "size": 4}
    if bare in ("double", "long double"):
        return {"type": t, "cls": "f64", "size": 8}
    if depth > 8:
        return {"type": t, "cls": "unknown", "size": 0}
    dw.at({off})
    die = dw.cache.get(off)
    if die is None:
        return {"type": t, "cls": "unknown", "size": 0}
    tag, at = die["tag"], die["at"]
    size = int(at.get("DW_AT_byte_size", "0"), 0) if at.get("DW_AT_byte_size") else 0
    if tag in ("DW_TAG_typedef", "DW_TAG_const_type", "DW_TAG_volatile_type", "DW_TAG_restrict_type"):
        o2, n2 = ref(at.get("DW_AT_type"))
        r = classify_type(dw, o2, n2, depth + 1)
        return {**r, "type": t or r["type"]}
    if tag == "DW_TAG_enumeration_type":
        return {"type": t, "cls": "int", "size": size or 4}
    if tag in ("DW_TAG_pointer_type", "DW_TAG_reference_type", "DW_TAG_rvalue_reference_type",
               "DW_TAG_ptr_to_member_type"):
        return {"type": t, "cls": "ptr", "size": 8}
    if tag == "DW_TAG_base_type":
        enc = at.get("DW_AT_encoding", "")
        if "float" in enc:
            return {"type": t, "cls": "f32" if size == 4 else "f64", "size": size}
        return {"type": t, "cls": "int", "size": size}
    if tag in ("DW_TAG_structure_type", "DW_TAG_class_type", "DW_TAG_union_type"):
        if at.get("DW_AT_declaration") and not size:
            return {"type": t, "cls": "rec", "size": 0}
        return {"type": t, "cls": "rec", "size": size}
    return {"type": t, "cls": "unknown", "size": size}


def bridge_notes(ret: dict, params: list[dict], variadic: bool) -> list[str]:
    """What a Win64 -> AAPCS64 thunk must do beyond moving registers."""
    notes = []
    if variadic:
        notes.append("variadic: AAPCS64 passes anonymous arguments on the stack on Darwin")
    for i, p in enumerate(params):
        if p["cls"] == "rec":
            sz = p["size"]
            if sz in (1, 2, 4, 8):
                notes.append(f"param {i}: record of {sz} bytes passed in a GPR by Win64; AAPCS64 likewise")
            else:
                notes.append(f"param {i}: record of {sz} bytes passed by hidden pointer in Win64; "
                             f"AAPCS64 passes it {'in registers' if sz <= 16 else 'by pointer'}")
        if p["cls"] == "unknown":
            notes.append(f"param {i}: type not resolved")
    if ret["cls"] == "rec":
        sz = ret["size"]
        if sz in (1, 2, 4, 8):
            notes.append(f"returns record of {sz} bytes in rax (Win64), x0 (AAPCS64)")
        else:
            notes.append(f"returns record of {sz} bytes: Win64 hidden pointer in rcx and back in rax; "
                         f"AAPCS64 {'x0/x1' if sz <= 16 else 'pointer in x8'}")
    if len(params) > 4:
        notes.append(f"{len(params)} parameters: Win64 passes those past the 4th on the stack, "
                     "above 32 bytes of home space")
    return notes


LIBC = {   # functions bound to the host C library: prototypes are standard
    "_memcpy": ("void*", ["void*", "const void*", "size_t"]),
    "_memmove": ("void*", ["void*", "const void*", "size_t"]),
    "_memset": ("void*", ["void*", "int", "size_t"]),
    "_memcmp": ("int", ["const void*", "const void*", "size_t"]),
    "_strlen": ("size_t", ["const char*"]),
    "_strcmp": ("int", ["const char*", "const char*"]),
    "_modf": ("double", ["double", "double*"]),
    "_snprintf": ("int", ["char*", "size_t", "const char*", "..."]),
    "_malloc": ("void*", ["size_t"]),
    "_free": ("void", ["void*"]),
    "_realloc": ("void*", ["void*", "size_t"]),
    "_acos": ("double", ["double"]),
    "_log": ("double", ["double"]),
    "_sinf": ("float", ["float"]),
    "_cosf": ("float", ["float"]),
    "_powf": ("float", ["float", "float"]),
    "_log2": ("double", ["double"]),
    "_abort": ("void", []),
}


def main() -> int:
    work = Path(load_env(REPO / ".work.conf")["SYBERIA_WORK"])
    # the match probe links in more of the runtime (less dead-stripped);
    # the stage-3 build is the fallback
    lib = work / "il2cpp-match/GameAssembly.dylib"
    if not lib.exists():
        lib = work / "libil2cpp/GameAssembly.dylib"
    dsym = Path(str(lib) + ".dSYM")
    dwarf_file = dsym / "Contents/Resources/DWARF/GameAssembly.dylib"
    if not dwarf_file.exists() or dwarf_file.stat().st_mtime < lib.stat().st_mtime:
        print("==> linking debug info (dsymutil)", flush=True)
        subprocess.run(["xcrun", "dsymutil", str(lib), "-o", str(dsym)], check=True)
    rm = json.loads((work / "bind/runtime_map.json").read_text())
    entries = rm["map"]

    # DWARF name to look up, and the linkage name to pick among overloads
    want: dict[str, tuple[str, str | None]] = {}     # va -> (plain name, linkage name)
    for va, e in entries.items():
        sym = e["symbol"].split("@")[0]
        if sym in LIBC:
            continue
        linkage = sym[1:] if sym.startswith("_") else sym
        if linkage.startswith("_Z"):
            dm = e["demangled"]
            head = dm[:dm.rfind("(")] if "(" in dm else dm
            head = re.sub(r"<[^<>]*>", "", re.sub(r"<[^<>]*>", "", head))
            plain = head.split("::")[-1].strip()
            want[va] = (plain, linkage)
        else:
            want[va] = (linkage, None)

    dw = Dwarf(dwarf_file)
    print(f"==> looking up {len(set(p for p, _ in want.values()))} names in DWARF", flush=True)
    dies = dw.find(sorted({p for p, _ in want.values()}))
    by_linkage, by_name = {}, collections.defaultdict(list)
    origins: dict[str, int] = {}     # linkage name -> abstract DIE (inline-only functions)
    for d in dies:
        ao_off, ao_name = ref(d["at"].get("DW_AT_abstract_origin"))
        if ao_off is not None and ao_name:
            origins.setdefault(ao_name, ao_off)
        if d["tag"] != "DW_TAG_subprogram":
            continue
        at = d["at"]
        ln = sval(at.get("DW_AT_linkage_name"))
        spec_off, spec_name = ref(at.get("DW_AT_specification"))
        if not ln and spec_name and spec_name.startswith("_Z"):
            ln = spec_name
        if ln:
            by_linkage.setdefault(ln, d)
        nm = sval(at.get("DW_AT_name"))
        if nm:
            by_name[nm].append(d)

    need = {origins[ln] for _, ln in want.values() if ln and ln not in by_linkage and ln in origins}
    dw.at(need)
    for ln, o in origins.items():
        if ln not in by_linkage and dw.cache.get(o) is not None:
            by_linkage[ln] = dw.cache[o]
    chosen: dict[str, dict] = {}
    for va, (plain, linkage) in want.items():
        d = by_linkage.get(linkage) if linkage else None
        if d is None and not linkage:
            cands = [x for x in by_name.get(plain, []) if "DW_AT_low_pc" in x["at"]]
            d = cands[0] if len(cands) == 1 else None
            if d is None and plain in origins:     # out-of-line copy of an inlined C function
                dw.at({origins[plain]})
                d = dw.cache.get(origins[plain])
        if d is not None:
            chosen[va] = d

    # declarations (return type of member functions defined out of line)
    spec = {ref(d["at"].get("DW_AT_specification"))[0] for d in chosen.values()
            if "DW_AT_type" not in d["at"] and d["at"].get("DW_AT_specification")}
    print(f"==> reading {len(spec)} declarations", flush=True)
    dw.at(spec)

    out, unresolved = {}, []
    notes_count = collections.Counter()
    for va, e in entries.items():
        sym = e["symbol"].split("@")[0]
        if sym in LIBC:
            r, ps = LIBC[sym]
            pl = [{"name": f"a{i}", "type": t, "cls": "ptr" if "*" in t else ("int" if t != "..." else "..."),
                   "size": 8} for i, t in enumerate(ps) if t != "..."]
            fcls = {"double": ("f64", 8), "float": ("f32", 4), "int": ("int", 4)}
            for p in pl:
                if p["type"] in fcls:
                    p["cls"], p["size"] = fcls[p["type"]]
            rc, rs = fcls.get(r, ("void", 0) if r == "void" else (("ptr" if "*" in r else "int"), 8))
            ret = {"type": r, "cls": rc, "size": rs}
            variadic = "..." in ps
            out[va] = {"symbol": e["symbol"], "kind": "libc", "ret": ret, "params": pl,
                       "variadic": variadic, "notes": bridge_notes(ret, pl, variadic)}
            continue
        d = chosen.get(va)
        if d is None:
            unresolved.append(va)
            continue
        at = d["at"]
        roff, rname = ref(at.get("DW_AT_type"))
        if roff is None and at.get("DW_AT_specification"):
            decl = dw.cache.get(ref(at["DW_AT_specification"])[0])
            if decl:
                roff, rname = ref(decl["at"].get("DW_AT_type"))
        ret = classify_type(dw, roff, rname)
        params, has_this, variadic = [], False, False
        for k in d["kids"]:
            if k["tag"] == "DW_TAG_unspecified_parameters":
                variadic = True
            if k["tag"] != "DW_TAG_formal_parameter":
                continue
            po, pn = ref(k["at"].get("DW_AT_type"))
            c = classify_type(dw, po, pn)
            art = "DW_AT_artificial" in k["at"]
            has_this |= art
            params.append({"name": sval(k["at"].get("DW_AT_name")) or ("this" if art else ""), **c})
        notes = bridge_notes(ret, params, variadic)
        for n in notes:
            notes_count[re.sub(r"^param \d+: |^\d+ parameters.*", lambda m: "more than 4 parameters"
                               if m.group(0)[0].isdigit() else "param: ", n).split(":")[0].split(" of ")[0]] += 1
        out[va] = {"symbol": e["symbol"], "kind": "member" if has_this else "function",
                   "ret": ret, "params": params, "variadic": variadic, "notes": notes,
                   "call_sites": e.get("call_sites", 0)}

    called = {va for va, e in entries.items() if e.get("call_sites")}
    res = {"prototypes": out, "unresolved": unresolved}
    (work / "bind/prototypes.json").write_text(json.dumps(res, indent=1))
    plain_cnt = sum(1 for v in out.values() if not v["notes"])
    print(f"    prototypes: {len(out)}/{len(entries)} matched functions "
          f"({len([v for v in called if v in out])}/{len(called)} of those game code calls)")
    print(f"    register-only (no special handling): {plain_cnt}; with notes: {len(out) - plain_cnt}")
    for k, n in notes_count.most_common():
        print(f"      {k}: {n}")
    if unresolved:
        print(f"    unresolved ({len(unresolved)}): " + ", ".join(
            entries[v]["demangled"][:50] for v in unresolved[:12]))
    print(f"    debug info: {dwarf_file}")
    print(f"    written: {work / 'bind/prototypes.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
