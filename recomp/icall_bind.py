"""Bind the Windows runtime's internal-call implementations to the native ones.

IL2CPP links the runtime's own internal calls (mscorlib, System) directly:
the generated method for `System.String::FastAllocateString(System.Int32)` is
`return il2cpp::icalls::mscorlib::System::String::FastAllocateString(length);`,
which MSVC compiles to a jump into the runtime. The runtime binding
(bind_runtime.py) names only the runtime functions that generated code calls
often enough to vote on; the rest would run as translated Windows runtime code,
against the Windows runtime's globals (its own garbage collector, for one),
which nothing initializes.

This finds them from the metadata instead. For each InternalCall method in
the signature dump (boot_game --icalls):
  - its method pointer comes from the code registration (module of its image,
    row of its token), and following the jumps from there gives the Windows
    implementation;
  - the native implementation is the runtime function with the same name
    under il2cpp::icalls::<assembly>:: and the same number of parameters
    (overloads are told apart by parameter kinds);
  - the signature is the icall's C shape from the dump.
"""
from __future__ import annotations

import json
import re
import struct
import subprocess

KIND = {"bool": "u8"}   # dump notation -> bridge notation, where they differ


def bridge_type(t) -> str | None:
    if isinstance(t, dict):
        return None   # value type by value: not in the bridge notation
    return KIND.get(t, t)


def demangle(symbols: list[str]) -> dict[str, str]:
    tool = subprocess.run(["xcrun", "--find", "llvm-cxxfilt"], capture_output=True, text=True).stdout.strip()
    out = subprocess.run([tool, "-_"], input="\n".join(symbols), capture_output=True, text=True).stdout.splitlines()
    return dict(zip(symbols, out))


NATIVE_KIND = [
    (re.compile(r"\*|&|^Il2Cpp|^intptr_t$|^uintptr_t$|^long$|^unsigned long$|^void\*"), "ptr|s64|u64"),
    (re.compile(r"^bool$"), "u8"),
    (re.compile(r"^(int|unsigned int|int32_t|uint32_t)$"), "s32|u32"),
    (re.compile(r"^(long long|unsigned long long|int64_t|uint64_t)$"), "s64|u64|ptr"),
    (re.compile(r"^(short|unsigned short|char16_t|Il2CppChar|uint16_t|int16_t)$"), "s16|u16"),
    (re.compile(r"^(signed char|unsigned char|char|uint8_t|int8_t)$"), "s8|u8"),
    (re.compile(r"^float$"), "f32"),
    (re.compile(r"^double$"), "f64"),
]


def split_params(s: str) -> list[str]:
    depth, cur, out = 0, "", []
    for ch in s:
        if ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return [] if out == ["void"] else out


def compatible(native: list[str], kinds: list[str]) -> bool:
    for n, k in zip(native, kinds):
        n = n.replace("const ", "").replace("volatile", "").strip()
        for pat, ok in NATIVE_KIND:
            if pat.search(n):
                if k not in ok.split("|"):
                    return False
                break
        # enums and other named types: anything integer-like passes
    return True


def native_icalls(symbols: set[str]) -> dict[tuple[str, int], list[tuple[str, list[str]]]]:
    """(Namespace::Class::Method, parameter count) -> [(symbol, parameter types)]"""
    cands = [s for s in symbols if "6icalls" in s]
    out: dict[tuple[str, int], list] = {}
    for sym, dem in demangle(cands).items():
        m = re.match(r"il2cpp::icalls::[A-Za-z_.]+::(.+?)\((.*)\)$", dem)
        if not m:
            continue
        params = split_params(m.group(2))
        out.setdefault((m.group(1), len(params)), []).append((sym, params))
    return out


def bindings(pe, reg: dict, dump_lines: list[str], ext: set[str], bound: set[int]) -> tuple[dict, dict]:
    """{va: bridge entry}, stats"""
    base, d = pe.image_base, pe.data
    u64 = lambda va: struct.unpack_from("<Q", d, pe.off(va - base))[0]
    u32 = lambda va: struct.unpack_from("<I", d, pe.off(va - base))[0]
    text = next(s for s in pe.sections if s["name"] == ".text")
    in_text = lambda va: text["va"] <= va - base < text["va"] + text["vsize"]
    code = lambda va: any(s["exec"] and s["va"] <= va - base < s["va"] + s["vsize"] for s in pe.sections)

    cr = reg["code_registration"]
    mods = {}
    for k in range(reg["counts"]["codeGenModulesCount"]):
        m = u64(u64(cr + 0x80) + 8 * k)
        name_va = u64(m)
        raw = d[pe.off(name_va - base): pe.off(name_va - base) + 256]
        mods[raw.split(b"\0")[0].decode()] = (u64(m + 0x10), u32(m + 0x08))

    def follow(va: int) -> int | None:
        """The end of a chain of jmp rel32/rel8, or None if va is not a jump."""
        hops = 0
        while hops < 8 and code(va):
            b = d[pe.off(va - base)]
            if b == 0xE9:
                va = (va + 5 + struct.unpack_from("<i", d, pe.off(va - base) + 1)[0]) & (2**64 - 1)
            elif b == 0xEB:
                va = va + 2 + struct.unpack_from("<b", d, pe.off(va - base) + 1)[0]
            else:
                break
            hops += 1
        return va if hops else None

    natives = native_icalls(ext)
    out: dict[int, dict] = {}
    st = {"icalls": 0, "runtime_icalls": 0, "no_method_pointer": 0, "not_a_jump_into_runtime": 0,
          "ambiguous": 0, "no_compatible_overload": 0, "value_type_by_value": 0, "bound": 0,
          "folded_duplicates": 0}
    for line in dump_lines:
        ic = json.loads(line)
        st["icalls"] += 1
        if ic.get("ret") is None or "token" not in ic:
            continue
        cls, rest = ic["name"].split("::", 1)
        meth = rest.split("(", 1)[0]
        nparams = len(ic["params"]) + (0 if ic["static"] else 1)
        cands = natives.get((cls.replace(".", "::") + "::" + meth, nparams), [])
        if not cands:
            continue   # not implemented in the runtime (UnityPlayer registers it by name)
        st["runtime_icalls"] += 1
        mp = mods.get(ic["image"])
        rid = ic["token"] & 0xFFFFFF
        if not mp or not (0 < rid <= mp[1]) or not u64(mp[0] + 8 * (rid - 1)):
            st["no_method_pointer"] += 1
            continue
        x = follow(u64(mp[0] + 8 * (rid - 1)))
        if x is None or not in_text(x):
            st["not_a_jump_into_runtime"] += 1
            continue
        params = ([] if ic["static"] else ["ptr"]) + ic["params"]
        kinds = [bridge_type(t) for t in params]
        ret = bridge_type(ic["ret"])
        if ret is None or None in kinds:
            st["value_type_by_value"] += 1
            continue
        # also with one candidate: other overloads may exist only inline
        # (Interlocked::CompareExchange exports just the int version)
        cands = [c for c in cands if compatible(c[1], kinds)]
        if len(cands) != 1:
            st["ambiguous" if cands else "no_compatible_overload"] += 1
            continue
        if x in out:
            st["folded_duplicates"] += 1   # identical implementations folded by the linker
            continue
        sym = cands[0][0]
        out[x] = {"kind": "bridge", "symbol": sym, "name": f"icall {ic['name']}"[:200], "ret": ret,
                  "params": kinds, "call_sites": 0, "source": "icall metadata"}
        st["bound"] += 1
    return out, st
