"""Find the game's Il2CppCodeRegistration and the call that registers it.

IL2CPP-generated code registers its tables once, from a static initializer:
    lea rdx,[g_MetadataRegistration] ; lea r8,[options] ; lea rcx,[g_CodeRegistration]
    jmp/call il2cpp_codegen_register
The registration is found from data alone: the module-name string
"mscorlib.dll" is pointed to by an Il2CppCodeGenModule, which sits in the
codeGenModules array, which the registration's last field points to (with its
count just before). Layout: Unity 2022.3, metadata v31 (il2cpp-class-internals.h).
"""
from __future__ import annotations

import collections
import struct

import iced_x86 as I

# Il2CppCodeRegistration field offsets (x64)
CR = {"reversePInvokeWrapperCount": 0x00, "genericMethodPointersCount": 0x10, "invokerPointersCount": 0x28,
      "invokerPointers": 0x30, "unresolvedIndirectCallCount": 0x38, "interopDataCount": 0x58,
      "interopData": 0x60, "codeGenModulesCount": 0x78, "codeGenModules": 0x80}


def _relocs(pe) -> set[int]:
    rva, size = pe.dirs[5]
    out = set()
    if not rva:
        return out
    p, end = pe.off(rva), pe.off(rva) + size
    while p + 8 <= end:
        page, bs = struct.unpack_from("<II", pe.data, p)
        if bs < 8:
            break
        for k in range((bs - 8) // 2):
            e = struct.unpack_from("<H", pe.data, p + 8 + 2 * k)[0]
            if e >> 12 == 10:
                out.add(page + (e & 0xFFF))
        p += bs
    return out


def find(pe) -> dict | None:
    """{'code_registration': va, 'counts': {...}, 'modules': [names], 'register_function': va
    (il2cpp_codegen_register), 'registration_function': va (s_Il2CppCodegenRegistration)}"""
    base, d = pe.image_base, pe.data
    u64 = lambda rva: struct.unpack_from("<Q", d, pe.off(rva))[0]
    u32 = lambda rva: struct.unpack_from("<I", d, pe.off(rva))[0]
    rel = _relocs(pe)
    pointing = collections.defaultdict(list)          # target rva -> slot rvas
    for slot in rel:
        try:
            pointing[u64(slot) - base].append(slot)
        except (ValueError, struct.error):
            pass
    s = d.find(b"mscorlib.dll\0")
    if s < 0:
        return None
    sec = next(x for x in pe.sections if x["raw"] <= s < x["raw"] + x["rsize"])
    name_rva = sec["va"] + s - sec["raw"]
    for module in pointing.get(name_rva, []):
        for arr_slot in pointing.get(module, []):
            for start in range(arr_slot - 8 * 4096, arr_slot + 8, 8):
                for ref in pointing.get(start, []):
                    n = u32(ref - 8)
                    if not (start + 8 * n > arr_slot and n < 4096):
                        continue
                    cr = ref - CR["codeGenModules"]
                    counts = {k: u32(cr + o) for k, o in CR.items() if k.endswith("Count")}
                    names = [pe.cstr(u64(u64(start + 8 * k) - base) - base) for k in range(n)]
                    target, lea = _register_call(pe, base + cr) or (None, None)
                    # the generated s_Il2CppCodegenRegistration() holding the lea; the
                    # runtime calls it through g_CodegenRegistration, a relocated pointer
                    fn = None
                    if lea is not None:
                        near = [t for t in pointing if lea - base - 64 <= t <= lea - base]
                        fn = base + max(near) if near else None
                    return {"code_registration": base + cr, "counts": counts, "modules": names,
                            "register_function": target, "registration_function": fn}
    return None


def _register_call(pe, cr_va: int) -> tuple[int, int] | None:
    """(target of the jmp/call right after `lea rcx,[code_registration]`, VA of the lea)."""
    base, d = pe.image_base, pe.data
    for sec in pe.sections:
        if not sec["exec"]:
            continue
        raw = d[sec["raw"]:sec["raw"] + min(sec["rsize"], sec["vsize"])]
        i = raw.find(b"\x48\x8d\x0d")      # lea rcx,[rip+disp32]
        while i >= 0:
            ip = base + sec["va"] + i
            disp = struct.unpack_from("<i", raw, i + 3)[0]
            if ip + 7 + disp == cr_va:
                for ins in I.Decoder(64, raw[i:i + 64], ip=ip):
                    if ins.mnemonic in (I.Mnemonic.JMP, I.Mnemonic.CALL) and ins.op0_kind == I.OpKind.NEAR_BRANCH64:
                        return ins.near_branch_target, ip
            i = raw.find(b"\x48\x8d\x0d", i + 1)
    return None


def function_pointers(pe, reg: dict) -> set[int]:
    """Every code address in the registration's tables: invokers, method
    pointers, adjustor thunks, generic method pointers, unresolved call stubs,
    reverse P/Invoke wrappers, interop functions, module initializers. Native
    code and translated code reach these only through the tables, and MSVC
    folds identical functions across sections, so they must all be seeds."""
    base, d = pe.image_base, pe.data
    u64 = lambda va: struct.unpack_from("<Q", d, pe.off(va - base))[0]
    u32 = lambda va: struct.unpack_from("<I", d, pe.off(va - base))[0]
    code = lambda v: any(s["exec"] and s["va"] <= v - base < s["va"] + s["vsize"] for s in pe.sections)
    out = set()

    def arr(ptr, n, stride=8, off=0):
        if not ptr:
            return
        for k in range(n):
            v = u64(ptr + k * stride + off)
            if v and code(v):
                out.add(v)

    cr, c = reg["code_registration"], reg["counts"]
    arr(u64(cr + 0x08), c["reversePInvokeWrapperCount"])
    arr(u64(cr + 0x18), c["genericMethodPointersCount"])
    arr(u64(cr + 0x30), c["invokerPointersCount"])
    for o in (0x40, 0x48, 0x50):
        arr(u64(cr + o), c["unresolvedIndirectCallCount"])
    arr(u64(cr + 0x60), c["interopDataCount"], 56, 0)          # Il2CppInteropData: 5 function pointers
    for f in (8, 16, 24, 32):
        arr(u64(cr + 0x60), c["interopDataCount"], 56, f)
    mods = u64(cr + 0x80)
    for k in range(c["codeGenModulesCount"]):
        m = u64(mods + 8 * k)
        arr(u64(m + 0x10), u32(m + 0x08))                        # methodPointers
        arr(u64(m + 0x20), u32(m + 0x18), 16, 8)                 # adjustorThunks {token, ptr}
        mi = u64(m + 0x68)                                       # moduleInitializer
        if mi and code(mi):
            out.add(mi)
    # genericAdjustorThunks has no count of its own: its entries are
    # consecutive relocated pointers to code
    p = u64(cr + 0x20)
    while p:
        try:
            v = u64(p)
        except (ValueError, struct.error):
            break
        if not (v and code(v)):
            break
        out.add(v)
        p += 8
    return out
