"""Bind the Windows runtime's exported il2cpp_* API to the native one.

GameAssembly.dll exports the embedding API (il2cpp_init, il2cpp_array_new_full,
...). Each export has a native twin with the same name and the signature in
Unity's il2cpp-api-functions.h. Many exports are a jump into the runtime
function that does the work (il2cpp_array_new_full -> Array::NewFull), and
generated code calls that function directly; following the jumps names it
too, with the export's signature, since a tail jump passes the arguments on
unchanged. The call-pattern binding misses such functions when generated code
calls them too rarely to vote (Array::NewFull: 41 call sites).
"""
from __future__ import annotations

import re
import struct
from pathlib import Path

FN_TYPE = re.compile(r"(Func|Callback|Pointer|Method)\b")


def c_kind(t: str) -> str | None:
    """API C type -> bridge notation (None: not passable as one register)."""
    t = re.sub(r"\b(const|volatile|struct)\b", "", t).strip()
    t = re.sub(r"\s+", " ", t)
    if t.endswith("[]"):
        return "ptr"
    if "*" in t:
        return "ptr"
    if FN_TYPE.search(t) and t not in ("Il2CppMethodPointer",):
        return None   # callbacks from guest code would need trampolines; leave them translated
    return {"void": "void", "bool": "u8", "char": "s8", "uint8_t": "u8", "int8_t": "s8",
            "int16_t": "s16", "uint16_t": "u16", "Il2CppChar": "u16",
            "int": "s32", "int32_t": "s32", "uint32_t": "u32", "unsigned int": "u32",
            "int64_t": "s64", "uint64_t": "u64", "size_t": "u64", "intptr_t": "s64", "uintptr_t": "u64",
            "il2cpp_array_size_t": "u64", "Il2CppGCHandle": "ptr", "float": "f32", "double": "f64",
            "Il2CppStat": "u32", "Il2CppRuntimeUnhandledExceptionPolicy": "u32", "Il2CppGCMode": "u32",
            }.get(t)


def api_signatures(header: Path) -> dict[str, tuple[str, list[str]] | None]:
    out = {}
    for m in re.finditer(r"^DO_API(?:_NO_RETURN)?\(\s*(.+?)\s*,\s*(il2cpp_\w+)\s*,\s*\((.*)\)\);", header.read_text(), re.M):
        ret, name, params = m.group(1), m.group(2), m.group(3).strip()
        ps = []
        if params and params != "void":
            depth, cur = 0, ""
            for ch in params + ",":
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if ch == "," and depth == 0:
                    ps.append(cur.strip())
                    cur = ""
                else:
                    cur += ch
        if any("..." in p or "(*" in p for p in ps):
            out[name] = None
            continue
        # drop the parameter name: the last identifier, unless the type is all there is
        types = []
        for p in ps:
            p = re.sub(r"\[\]$", "*", p.strip())
            mm = re.match(r"(.*?[\s\*&])(\w+)$", p)
            types.append(mm.group(1).strip() if mm and mm.group(1).strip() else p)
        k = [c_kind(t) for t in types]
        r = c_kind(ret)
        out[name] = None if r is None or None in k else (r, k)
    return out


def export_table(pe) -> dict[str, int]:
    """export name -> VA"""
    rva, _ = pe.dirs[0]
    if not rva:
        return {}
    d, p = pe.data, pe.off(rva)
    n_funcs, n_names, funcs, names, ords = struct.unpack_from("<IIIII", d, p + 20)
    out = {}
    for i in range(n_names):
        name = pe.cstr(struct.unpack_from("<I", d, pe.off(names) + 4 * i)[0])
        o = struct.unpack_from("<H", d, pe.off(ords) + 2 * i)[0]
        out[name] = pe.image_base + struct.unpack_from("<I", d, pe.off(funcs) + 4 * o)[0]
    return out


def bindings(pe, header: Path, ext: set[str]) -> tuple[dict[int, dict], dict]:
    base, d = pe.image_base, pe.data
    code = lambda va: any(s["exec"] and s["va"] <= va - base < s["va"] + s["vsize"] for s in pe.sections)
    sigs = api_signatures(header)
    out: dict[int, dict] = {}
    st = {"exports": 0, "bound_exports": 0, "bound_jump_targets": 0, "no_signature": 0, "not_native": 0,
          "shared_targets": 0}
    for name, va in sorted(export_table(pe).items()):
        if not name.startswith("il2cpp_"):
            continue
        st["exports"] += 1
        sig = sigs.get(name)
        if sig is None:
            st["no_signature"] += 1
            continue
        sym = "_" + name
        if sym not in ext:
            st["not_native"] += 1
            continue
        ret, params = sig
        entry = {"kind": "bridge", "symbol": sym, "name": f"export {name}", "ret": ret, "params": params,
                 "call_sites": 0, "source": "export"}
        out[va] = dict(entry)
        st["bound_exports"] += 1
        # follow tail jumps into the function that does the work
        x, hops = va, 0
        while hops < 4 and code(x) and d[pe.off(x - base)] in (0xE9, 0xEB):
            if d[pe.off(x - base)] == 0xE9:
                x = (x + 5 + struct.unpack_from("<i", d, pe.off(x - base) + 1)[0]) & (2**64 - 1)
            else:
                x = x + 2 + struct.unpack_from("<b", d, pe.off(x - base) + 1)[0]
            hops += 1
        if hops and code(x):
            if x in out and out[x]["symbol"] != sym:
                # two exports jump to one function (they differ only in what the
                # caller passes): keep the first; both natives do the same
                st["shared_targets"] += 1
                continue
            e = dict(entry)
            e["name"] = f"export {name} (jump target)"
            out[x] = e
            st["bound_jump_targets"] += 1
    return out, st
