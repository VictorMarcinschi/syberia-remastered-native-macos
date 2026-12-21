#!/usr/bin/env python3
"""Static recompiler: x86-64 Windows PE code -> C (then clang -> arm64).

Reads a PE image supplied by the user and writes C into --out (which must be
outside this repository). The output is built against recomp/runtime.

    .venv/bin/python -I recomp/x64recomp.py <image.dll> --out <dir>
        [--section NAME ...]   only start functions in these sections
        [--seeds FILE]         extra entry VAs, one hex number per line
        [--per-file N]         functions per generated .c file
        [--stats-only]         analyse and report, don't write C
        [--bridge FILE]        runtime functions replaced by calls into native
                               code (recomp/bridge.py; keys are VAs or
                               "export:<name>")

Model (see recomp/runtime/recomp.h): each guest function is `int F_<va>(Ctx*)`.
Registers are C locals inside a function and live in Ctx across calls; flags
are local booleans recomputed at each instruction (clang deletes dead ones);
guest memory is host memory.
"""
from __future__ import annotations

import argparse
import collections
import re
import json
import struct
import sys
import time
from pathlib import Path

import iced_x86 as I
from iced_x86 import ConditionCode as CC
from iced_x86 import FlowControl as FC
from iced_x86 import Mnemonic as M
from iced_x86 import OpKind as K
from iced_x86 import Register as R
from iced_x86 import RegisterExt as RX

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))
from analyze import PE  # noqa: E402
sys.path.insert(0, str(REPO / "recomp"))
import ehinfo  # noqa: E402

_INFO = I.InstructionInfoFactory()
_WRITES = (I.OpAccess.WRITE, I.OpAccess.READ_WRITE, I.OpAccess.COND_WRITE, I.OpAccess.READ_COND_WRITE)


def written_regs(ins) -> list:
    """Registers an instruction writes (explicitly or implicitly)."""
    return [u.register for u in _INFO.info(ins).used_registers() if u.access in _WRITES]

GPR_NAMES = ["rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
             "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"]
GPR64 = [R.RAX, R.RCX, R.RDX, R.RBX, R.RSP, R.RBP, R.RSI, R.RDI,
         R.R8, R.R9, R.R10, R.R11, R.R12, R.R13, R.R14, R.R15]
GPR_INDEX = {r: i for i, r in enumerate(GPR64)}
HIGH8 = {R.AH: 0, R.CH: 1, R.DH: 2, R.BH: 3}
UT = {8: "u8", 16: "u16", 32: "u32", 64: "u64"}
ST = {8: "s8", 16: "s16", 32: "s32", 64: "s64"}
MASK = {8: 0xFF, 16: 0xFFFF, 32: 0xFFFFFFFF, 64: 0xFFFFFFFFFFFFFFFF}
IMM_KINDS = {K.IMMEDIATE8, K.IMMEDIATE16, K.IMMEDIATE32, K.IMMEDIATE64, K.IMMEDIATE8TO16,
             K.IMMEDIATE8TO32, K.IMMEDIATE8TO64, K.IMMEDIATE32TO64, K.IMMEDIATE8_2ND}

COND = {
    CC.O: "OF", CC.NO: "!OF", CC.B: "CF", CC.AE: "!CF", CC.E: "ZF", CC.NE: "!ZF",
    CC.BE: "(CF|ZF)", CC.A: "(!CF&&!ZF)", CC.S: "SF", CC.NS: "!SF", CC.P: "PF", CC.NP: "!PF",
    CC.L: "(SF!=OF)", CC.GE: "(SF==OF)", CC.LE: "(ZF||SF!=OF)", CC.G: "(!ZF&&SF==OF)",
}


class Unsupported(Exception):
    pass


def mem_bits(ins: I.Instruction) -> int:
    return I.MemorySizeExt.size(ins.memory_size) * 8


# ============================================================================ image
class Image:
    def __init__(self, path: Path):
        self.pe = PE(path)
        self.base = self.pe.image_base
        self.exec = [s for s in self.pe.sections if s["exec"]]
        self.decoders = {}
        for s in self.exec:
            raw = self.pe.data[s["raw"]: s["raw"] + min(s["rsize"], s["vsize"])]
            raw = raw + b"\0" * (s["vsize"] - len(raw))
            self.decoders[s["name"]] = (self.base + s["va"], len(raw), I.Decoder(64, raw, ip=self.base + s["va"]))
        self.relocs = self._relocs()

    def sec_of(self, va: int):
        for s in self.exec:
            lo = self.base + s["va"]
            if lo <= va < lo + s["vsize"]:
                return s
        return None

    def is_code(self, va: int) -> bool:
        return self.sec_of(va) is not None

    def decode(self, va: int) -> I.Instruction:
        s = self.sec_of(va)
        lo, n, dec = self.decoders[s["name"]]
        dec.position = va - lo
        dec.ip = va
        return dec.decode()

    def read(self, va: int, n: int) -> bytes:
        o = self.pe.off(va - self.base)
        return self.pe.data[o:o + n]

    def _relocs(self) -> set[int]:
        """VAs of DIR64 relocation slots."""
        rva, size = self.pe.dirs[5] if len(self.pe.dirs) > 5 else (0, 0)
        out = set()
        if not rva:
            return out
        p, end = self.pe.off(rva), self.pe.off(rva) + size
        d = self.pe.data
        while p + 8 <= end:
            page, bsize = struct.unpack_from("<II", d, p)
            if bsize < 8:
                break
            for i in range((bsize - 8) // 2):
                e = struct.unpack_from("<H", d, p + 8 + 2 * i)[0]
                if e >> 12 == 10:
                    out.add(self.base + page + (e & 0xFFF))
            p += bsize
        return out

    def u64_at(self, va: int) -> int:
        return struct.unpack("<Q", self.read(va, 8))[0]


# ======================================================================= discovery
class Program:
    def __init__(self, img: Image, sections: list[str] | None, extra: list[int], bridge: dict | None = None):
        self.img = img
        base = img.base
        self.bounds: dict[int, int] = {}       # pdata begin -> end (VA)
        for b, e in img.pe.functions():
            va = base + b
            if img.is_code(va):
                self.bounds[va] = base + e
        self.sorted_bounds = sorted(self.bounds.items())
        seeds = set()

        def ok(va):
            s = img.sec_of(va)
            return s is not None and (not sections or s["name"] in sections)

        seeds |= {va for va in self.bounds if ok(va)}
        for name, rva in self.exports():
            if ok(base + rva):
                seeds.add(base + rva)
        for slot in img.relocs:
            if img.is_code(slot):
                continue  # reloc inside code: an absolute immediate, handled per instruction
            try:
                v = img.u64_at(slot)
            except ValueError:
                continue
            if ok(v):
                seeds.add(v)
        seeds |= {v for v in extra if img.is_code(v)}
        self.seeds = seeds
        self.jtables: dict[int, list[int]] = {}   # VA of `jmp reg` -> case targets
        self.load_eh(ok)
        # runtime functions replaced by thunks into native code
        self.bridge: dict[int, dict] = {}
        exports = dict(self.exports())
        for k, e in (bridge or {}).items():
            va = base + exports[k[7:]] if k.startswith("export:") else int(k, 16)
            self.bridge[va] = e
            if img.is_code(va):
                self.seeds.add(va)

    def load_eh(self, ok):
        """C++ EH tables: funclets become functions; catch continuations are
        extra roots of their parent function (resumed after a catch), not seeds."""
        img, base = self.img, self.img.base
        t = ehinfo.EHTables(img.pe, base)
        t.handler_names = ehinfo.identify_handlers(img.pe, base)
        self.eh: dict[int, ehinfo.FuncEH] = {}
        self.unwind_rva: dict[int, int] = {}
        for b, _e, u in img.pe.pdata_entries():
            self.unwind_rva[base + b] = u
            if ok(base + b):
                fe = t.read(b, u)
                if fe is not None:
                    self.eh[fe.func] = fe
        import bisect
        import dataclasses

        def owner(va):   # pdata function containing va
            i = bisect.bisect_right(self.sorted_bounds, (va, 1 << 64)) - 1
            if i >= 0 and self.sorted_bounds[i][0] <= va < self.sorted_bounds[i][1]:
                return self.sorted_bounds[i][0]
            return None

        self.conts: dict[int, set[int]] = collections.defaultdict(set)
        funclet_scope, cleanups, lost = {}, set(), 0
        for f, fe in list(self.eh.items()):
            if fe.base != -1:
                continue
            for tr in fe.tries:
                for h in tr.handlers:
                    self.seeds.add(h.funclet)
                    if fe.kind == "fh3":
                        funclet_scope[h.funclet] = (h.frame, tr.high, tr.catch_high)
                    found = set(h.continuations)
                    # catch funclets end in `lea rax,[rip+continuation]; ret`
                    instrs, _, _ = self.walk(h.funclet)
                    for ins in instrs.values():
                        if ins.mnemonic == M.LEA and ins.is_ip_rel_memory_operand and \
                                ins.op0_kind == K.REGISTER and ins.op0_register == R.RAX:
                            found.add(ins.ip_rel_memory_address)
                    for c in found:
                        o = owner(c)
                        if o is not None and o != c:
                            self.conts[o].add(c)
            for _n, act in fe.unwind:
                if act is not None and img.is_code(act):
                    self.seeds.add(act)
                    cleanups.add(act)
        # FH3 funclets carry their parent's tables: give catch funclets their own
        # scope; cleanup funclets get none (a throw out of a cleanup terminates)
        for va, (frame, high, chigh) in funclet_scope.items():
            if va in self.eh:
                self.eh[va] = dataclasses.replace(self.eh[va], is_catch=True, disp_frame=frame,
                                                  base=high, base_catch_high=chigh)
        for va in cleanups - set(funclet_scope):
            if va in self.eh and self.eh[va].kind == "fh3":
                del self.eh[va]
        lost = sum(len(cs) for o, cs in self.conts.items() if o not in self.eh)
        # functions replaced by host code: statically linked _CxxThrowException
        self.host_impl = {va: "rc_cxx_throw" for va in ehinfo.find_cxx_throw(img.pe, base)}
        self.cont_of = {c: f for f, cs in self.conts.items() for c in cs}
        self.seeds -= set(self.cont_of)
        self.eh_stats = {"functions": len(self.eh), "handlers": dict(collections.Counter(t.handler_names.values())),
                         "continuations": len(self.cont_of), "continuations_outside_eh_functions": lost,
                         "host_throw": [hex(v) for v in sorted(self.host_impl)]}

    def exports(self):
        pe = self.img.pe
        rva, size = pe.dirs[0]
        if not rva:
            return []
        p = pe.off(rva)
        n_funcs, n_names, a_funcs, a_names, a_ords = struct.unpack_from("<IIIII", pe.data, p + 20)
        out = []
        for i in range(n_names):
            name = pe.cstr(struct.unpack_from("<I", pe.data, pe.off(a_names) + 4 * i)[0])
            ordi = struct.unpack_from("<H", pe.data, pe.off(a_ords) + 2 * i)[0]
            frva = struct.unpack_from("<I", pe.data, pe.off(a_funcs) + 4 * ordi)[0]
            out.append((name, frva))
        return out

    def bound_of(self, va: int) -> int | None:
        """End of the pdata range containing va, or None (leaf code)."""
        import bisect
        i = bisect.bisect_right(self.sorted_bounds, (va, 1 << 64)) - 1
        if i >= 0:
            b, e = self.sorted_bounds[i]
            if b <= va < e:
                return e
        return None

    # bind_runtime.py reads a function's calls across the chained chunks it
    # falls through into (its call-sequence evidence was built that way);
    # translation stops at them
    walk_through_chunks = False

    def walk(self, entry: int):
        """Decode the code reachable from entry. Returns (instrs by VA, calls, tails, bad)."""
        end = self.bound_of(entry)
        instrs: dict[int, I.Instruction] = {}
        calls, tails = set(), set()
        self.last_refs = set()
        work = [entry] + sorted(getattr(self, "conts", {}).get(entry, ()))
        while work:
            va = work.pop()
            run = []
            while va not in instrs:
                if not self.img.is_code(va):
                    tails.add(va)
                    break
                if run and va in self.seeds and va != entry and not self.walk_through_chunks:
                    # falling through into another function's start (MSVC
                    # splits a function where its chained .pdata chunk
                    # begins): continue there, don't decode a copy of it
                    tails.add(va)
                    break
                ins = self.img.decode(va)
                instrs[va] = ins
                run.append(ins)
                fc = ins.flow_control
                if fc == FC.INDIRECT_BRANCH and ins.mnemonic == M.JMP:
                    pre = self.fall_in(entry) if run[0].ip == entry else []
                    tbl = self.jump_table(pre + run, ins, entry, end, instrs) or [
                        t for t in self.jtables.get(ins.ip, []) if end is None or entry <= t < end]
                    if tbl:
                        self.jtables[ins.ip] = tbl
                        for t in tbl:
                            if t == entry:
                                continue
                            if self.is_local(entry, end, t):
                                work.append(t)
                            else:
                                tails.add(t)   # becomes a function: the case leaves by a tail call
                if ins.code == I.Code.INVALID or fc == FC.INTERRUPT and ins.mnemonic == M.INT3:
                    break
                if fc in (FC.CALL,) and ins.op0_kind in (K.NEAR_BRANCH64,):
                    calls.add(ins.near_branch_target)
                if ins.mnemonic == M.LEA and ins.is_ip_rel_memory_operand and self.img.is_code(ins.ip_rel_memory_address) \
                        and ins.ip_rel_memory_address not in getattr(self, "cont_of", ()):
                    self.last_refs.add(ins.ip_rel_memory_address)   # address-taken function
                if fc in (FC.UNCONDITIONAL_BRANCH, FC.CONDITIONAL_BRANCH) and ins.op0_kind == K.NEAR_BRANCH64:
                    t = ins.near_branch_target
                    if self.is_local(entry, end, t):
                        work.append(t)
                    else:
                        tails.add(t)
                if fc in (FC.UNCONDITIONAL_BRANCH, FC.INDIRECT_BRANCH, FC.RETURN, FC.EXCEPTION):
                    break
                if fc == FC.INTERRUPT and ins.mnemonic == M.INT3:
                    break
                va = ins.next_ip
        return instrs, calls, tails

    # the five flags the translation models, in Ctx.fl order
    FLAG_ORDER = ("CF", "ZF", "SF", "OF", "PF")
    _RF = ((I.RflagsBits.CF, 1), (I.RflagsBits.ZF, 2), (I.RflagsBits.SF, 4),
           (I.RflagsBits.OF, 8), (I.RflagsBits.PF, 16))

    @classmethod
    def _flag_mask(cls, bits: int) -> int:
        return sum(m for rf, m in cls._RF if bits & rf)

    def flags_in(self, entry: int) -> int:
        """Flags (mask over FLAG_ORDER) that code at `entry` reads before
        writing them on some path. Non-zero only for code entered by a jump
        from another function, such as a cold fragment that starts with `je`:
        each translated function has its own flag variables, so the jump
        passes those flags through Ctx.fl."""
        cache = self.__dict__.setdefault("_flags_in", {})
        if entry in cache:
            return cache[entry]
        refs = getattr(self, "last_refs", set())
        instrs, _, _ = self.walk(entry)
        self.last_refs = refs
        live, seen, work = 0, set(), [(entry, 0)]
        while work:
            va, have = work.pop()
            while (va, have) not in seen:
                seen.add((va, have))
                ins = instrs.get(va)
                if ins is None:
                    break                      # left the function
                live |= self._flag_mask(ins.rflags_read) & ~have
                have |= self._flag_mask(ins.rflags_modified)
                fc = ins.flow_control
                if fc == FC.CALL or fc == FC.INDIRECT_CALL:
                    have = 31                  # undefined after a call: nothing reads them
                if fc == FC.CONDITIONAL_BRANCH and ins.op0_kind == K.NEAR_BRANCH64:
                    work.append((ins.near_branch_target, have))
                elif fc == FC.UNCONDITIONAL_BRANCH:
                    if ins.op0_kind == K.NEAR_BRANCH64:
                        work.append((ins.near_branch_target, have))
                    break
                elif fc in (FC.INDIRECT_BRANCH, FC.RETURN, FC.EXCEPTION, FC.INTERRUPT):
                    break
                va = ins.next_ip
        cache[entry] = live
        return live

    def jump_table(self, run: list, jmp, entry: int, end: int | None, decoded: dict | None = None) -> list[int]:
        """Recover a jump table for `jmp reg` from the instructions just before it.

        Handles  lea B,[rip+X] ; mov{sxd} R,dword [B+I*4(+D)] ; add R,B ; jmp R
        (clang: entries relative to the table; MSVC: X is the image base and D
        the table RVA). Targets are X + entry. Table length comes from a
        preceding `cmp I,N` + `ja/jae`, else entries are read while they land
        inside the function. MSVC often loads the image base once at the
        function's entry (memset, memcpy): then the lea is taken from the
        function's other decoded instructions, if they set B to one value.
        """
        if jmp.op0_kind != K.REGISTER:
            return []
        R_ = RX.full_register(jmp.op0_register)
        full = lambda r: RX.full_register(r)
        # 1. add D,S with D == jump register; one of D/S is the table base, the other the entry
        add = None
        k_add = None
        for k in range(len(run) - 2, -1, -1):
            ins = run[k]
            if ins.mnemonic == M.ADD and ins.op0_kind == K.REGISTER and ins.op1_kind == K.REGISTER \
                    and full(ins.op0_register) == R_:
                add, k_add = ins, k
                break
        if add is None:
            return []
        pair = {full(add.op0_register), full(add.op1_register)}
        load = lea = None
        for ins in reversed(run[:k_add]):
            if load is None and ins.mnemonic in (M.MOV, M.MOVSXD) and ins.op0_kind == K.REGISTER and \
                    full(ins.op0_register) in pair and ins.op1_kind == K.MEMORY and \
                    ins.memory_index != R.NONE and ins.memory_index_scale == 4 and mem_bits(ins) == 32:
                load = ins
                continue
            if load is not None and ins.mnemonic == M.LEA and ins.is_ip_rel_memory_operand and \
                    ins.op0_kind == K.REGISTER and full(ins.op0_register) == full(load.memory_base) and \
                    full(ins.op0_register) in pair and full(ins.op0_register) != full(load.op0_register):
                lea = ins
                break
        if load and not lea and decoded:
            b = full(load.memory_base)
            if b in pair and b != full(load.op0_register) and \
                    not any(RX.full_register(r) == b for i2 in run for r in written_regs(i2)):
                xs = {i2.ip_rel_memory_address for i2 in decoded.values()
                      if i2.mnemonic == M.LEA and i2.is_ip_rel_memory_operand and i2.op0_kind == K.REGISTER
                      and full(i2.op0_register) == b}
                writers = [i2 for i2 in decoded.values() if any(RX.full_register(r) == b for r in written_regs(i2))]
                if len(xs) == 1 and all(i2.mnemonic == M.LEA for i2 in writers):
                    lea = next(i2 for i2 in writers)
        image_base_guess = False
        if load and not lea:
            # MSVC loads the image base into a register once (at the entry, or
            # between the load and the add) and indexes tables by their RVA:
            # try X = image base; the table must then check out (bounded, or
            # entries inside the function)
            image_base_guess = True
        if not load:
            return []
        X = lea.ip_rel_memory_address if lea else self.img.base
        disp = load.memory_displacement
        if disp >= 1 << 63:
            disp -= 1 << 64
        T = X + disp
        signed = load.mnemonic == M.MOVSXD
        # MSVC's two-level switch: movzx I, byte [B+J+D2] picks the case, then
        # the dword table above maps it to an address. The bound is on J.
        index = full(load.memory_index)
        bytes_at = None
        k_load = next(k for k in range(k_add - 1, -1, -1) if run[k] is load)
        for ins in reversed(run[:k_load]):
            if any(RX.full_register(r) == index for r in written_regs(ins)):
                if ins.mnemonic == M.MOVZX and ins.op1_kind == K.MEMORY and mem_bits(ins) == 8 and \
                        full(ins.memory_base) == full(load.memory_base) and ins.memory_index != R.NONE and \
                        ins.memory_index_scale == 1:
                    d2 = ins.memory_displacement
                    bytes_at = X + (d2 - (1 << 64) if d2 >= 1 << 63 else d2)
                    index = full(ins.memory_index)
                break
        # copies of the index before it (movsxd rax,edx after `cmp edx,N; ja`)
        aliases = {index}
        for ins in reversed(run[:k_load]):
            if ins.mnemonic in (M.MOVSXD, M.MOV, M.MOVZX) and ins.op0_kind == K.REGISTER and \
                    ins.op1_kind == K.REGISTER and full(ins.op0_register) in aliases:
                aliases.add(full(ins.op1_register))
        # 2. bound: nearest preceding cmp/sub r,imm followed by ja/jae
        count = None
        for k in range(len(run) - 2, -1, -1):
            ins = run[k]
            if ins.mnemonic in (M.CMP, M.SUB) and ins.op1_kind in IMM_KINDS and k + 1 < len(run) and \
                    run[k + 1].mnemonic in (M.JA, M.JAE):
                # only a bound on the index itself (memset's `cmp r8,0x80` bounds a loop)
                if ins.op0_kind == K.REGISTER and full(ins.op0_register) in aliases:
                    n = ins.immediate(1) & 0xFFFFFFFF
                    count = n + 1 if run[k + 1].mnemonic == M.JA else n
                break
        if image_base_guess and count is None:
            return []   # a guessed base needs a bound to be trusted
        if bytes_at is not None:
            if count is None or count > 4096:
                return []
            try:
                cases = self.img.read(bytes_at, count)
            except (ValueError, struct.error):
                return []
            count = max(cases) + 1
        targets = []
        for i in range(count if count is not None else 1024):
            try:
                e = struct.unpack("<I", self.img.read(T + 4 * i, 4))[0]
            except (ValueError, struct.error):
                break
            if signed and e >= 1 << 31:
                e -= 1 << 32
            t = (X + e) & 0xFFFFFFFFFFFFFFFF
            inside = self.img.is_code(t) and (end is None or entry <= t < end)
            if not inside:
                if count is None:
                    break   # unbounded: entries end where they leave the function
                if not self.img.is_code(t):
                    return []   # a bounded table must be entirely valid
                if image_base_guess and (abs(t - jmp.ip) > 0x10000 or self.bound_of(t) is None):
                    return []   # a guessed base: cases must be nearby unwindable code
                # bounded: a case in another function (a chained chunk, or the
                # default branch's cold block) is left by a tail call
            targets.append(t)
        return targets

    def fall_in(self, entry: int) -> list:
        """The instructions that fall through into entry from the .pdata range
        ending there (MSVC splits a function into chained chunks; a switch's
        bound check and base lea may sit in the chunk before its jmp)."""
        import bisect
        i = bisect.bisect_left(self.sorted_bounds, (entry,)) - 1
        if i < 0 or self.sorted_bounds[i][1] != entry:
            return []
        b = self.sorted_bounds[i][0]
        out, va = [], b
        try:
            while va < entry:
                ins = self.img.decode(va)
                out.append(ins)
                va = ins.next_ip
        except Exception:
            return []
        if va != entry or not out or out[-1].flow_control in (FC.UNCONDITIONAL_BRANCH, FC.RETURN,
                                                               FC.INDIRECT_BRANCH, FC.INTERRUPT):
            return []
        return out[-24:]

    def is_local(self, entry: int, end: int | None, t: int) -> bool:
        if t == entry:
            return True
        if t in self.seeds:
            return False
        if end is not None:
            return entry <= t < end
        return True

    def discover(self):
        """Iterate until every call or out-of-function jump target is a seed."""
        done: set[int] = set()
        while True:
            todo = sorted(self.seeds - done)
            if not todo:
                break
            for va in todo:
                done.add(va)
                _, calls, tails = self.walk(va)
                for t in calls | tails | self.last_refs:
                    if self.img.is_code(t):
                        self.seeds.add(t)
        return sorted(self.seeds)


# ======================================================================= emitter
class Emitter:
    def __init__(self, img: Image):
        self.img = img
        self.unsupported = collections.Counter()
        self.unrecovered_tables: set[int] = set()

    # ---- registers ---------------------------------------------------------
    def greg(self, reg) -> tuple[str, int, bool]:
        """(local name, width bits, is_high8) for a GPR operand."""
        if reg in HIGH8:
            return GPR_NAMES[HIGH8[reg]], 8, True
        full = RX.full_register(reg)
        if full not in GPR_INDEX:
            raise Unsupported(f"register {reg}")
        return GPR_NAMES[GPR_INDEX[full]], RX.size(reg) * 8, False

    def reg_r(self, reg) -> str:
        if RX.is_xmm(reg):
            return f"x{reg - R.XMM0}"
        n, w, hi = self.greg(reg)
        if hi:
            return f"((u8)({n}>>8))"
        return n if w == 64 else f"(({UT[w]}){n})"

    def reg_w(self, reg, expr: str) -> str:
        n, w, hi = self.greg(reg)
        if hi:
            return f"{n}=({n}&~0xff00ull)|((u64)(u8)({expr})<<8);"
        if w == 64:
            return f"{n}=(u64)({expr});"
        if w == 32:
            return f"{n}=(u32)({expr});"
        return f"{n}=({n}&~{hex(MASK[w])}ull)|({UT[w]})({expr});"

    # ---- memory --------------------------------------------------------------
    def ea(self, ins) -> str:
        if ins.memory_segment in (R.FS, R.GS) and ins.segment_prefix != R.NONE:
            seg = "c->teb"
        else:
            seg = None
        if ins.is_ip_rel_memory_operand:
            rva = ins.ip_rel_memory_address - self.img.base
            e = f"IMG({hex(rva)})"
        else:
            parts = []
            if ins.memory_base != R.NONE:
                parts.append(self.addr_reg(ins.memory_base))
            if ins.memory_index != R.NONE:
                ix = self.addr_reg(ins.memory_index)
                sc = ins.memory_index_scale
                parts.append(ix if sc == 1 else f"{ix}*{sc}")
            disp = ins.memory_displacement
            if ins.memory_displ_size and disp:
                if disp >= 1 << 63:
                    disp -= 1 << 64
                parts.append(hex(disp) if disp >= 0 else f"(u64){disp}ll")
            e = "+".join(parts) if parts else "0"
            if not parts:
                e = "0"
        if seg:
            e = f"({seg}+{e})"
        return f"(u64)({e})"

    def addr_reg(self, reg) -> str:
        n, w, hi = self.greg(reg)
        return n if w == 64 else f"(u64)(u32){n}"

    # ---- operands ------------------------------------------------------------
    def width(self, ins, i=0) -> int:
        k = ins.op_kind(i)
        if k == K.REGISTER:
            return RX.size(ins.op_register(i)) * 8
        if k == K.MEMORY:
            return mem_bits(ins)
        raise Unsupported("width of immediate")

    def rd(self, ins, i, w=None) -> str:
        k = ins.op_kind(i)
        if k == K.REGISTER:
            return self.reg_r(ins.op_register(i))
        if k == K.MEMORY:
            w = w or mem_bits(ins)
            return f"R{w}(ea)"
        if k in IMM_KINDS:
            w = w or 64
            v = ins.immediate(i) & MASK[w]
            if self.reloc_in(ins) and w == 64:
                return f"IMG({hex(v - self.img.base)})"
            return f"({UT[w]}){hex(v)}ull"
        raise Unsupported(f"operand kind {k}")

    def wr(self, ins, i, expr, w=None) -> str:
        k = ins.op_kind(i)
        if k == K.REGISTER:
            return self.reg_w(ins.op_register(i), expr)
        if k == K.MEMORY:
            w = w or mem_bits(ins)
            return f"W{w}(ea,{expr});"
        raise Unsupported("write to non-register/memory")

    def reloc_in(self, ins) -> bool:
        return any(a in self.img.relocs for a in range(ins.ip, ins.next_ip))

    # ---- flags ---------------------------------------------------------------
    @staticmethod
    def f_logic(w, r):
        return f"CF=0;OF=0;ZF=({r})==0;SF=(({ST[w]})({r}))<0;PF=rc_parity({r});"

    @staticmethod
    def f_add(w, a, b, r):
        return (f"CF=({r})<({a});ZF=({r})==0;SF=(({ST[w]})({r}))<0;"
                f"OF=(({ST[w]})((({a})^({r}))&(({b})^({r}))))<0;PF=rc_parity({r});")

    @staticmethod
    def f_sub(w, a, b, r):
        return (f"CF=({a})<({b});ZF=({r})==0;SF=(({ST[w]})({r}))<0;"
                f"OF=(({ST[w]})((({a})^({b}))&(({a})^({r}))))<0;PF=rc_parity({r});")

    # ---- control flow helpers ------------------------------------------------
    def call_seq(self, ins, target_expr: str, direct: str | None, fn=None) -> str:
        ret = f"IMG({hex(ins.next_ip - self.img.base)})"
        call = f"{direct}(c);" if direct else f"rc_call(c,{target_expr});"
        # EH state of this call site: MSVC looks it up by the return address
        est = f"est={fn.eh.state_at(ins.next_ip)};" if fn is not None and fn.eh else ""
        # RC_STACK_*: debug check, empty unless built with -DRC_CHECK_STACK (recomp.h)
        return (f"{est}RC_STACK_PRE rsp-=8;W64(rsp,{ret});SPILL();{call}RELOAD();"
                f"RC_STACK_POST({target_expr},{ins.ip:#x}ull);")

    # ---- one instruction -----------------------------------------------------
    def emit(self, ins, fn) -> str:
        m = ins.mnemonic
        h = getattr(self, "i_" + I.Mnemonic_.to_string(m) if hasattr(I, "Mnemonic_") else "", None) if False else None
        name = MNEMONIC_NAME.get(m)
        h = getattr(self, "i_" + name, None) if name else None
        if h is None:
            raise Unsupported(name or str(m))
        if ins.has_lock_prefix and name not in LOCK_OK:
            raise Unsupported("lock " + name)
        body = h(ins, fn)
        if not body:
            return ""
        pre = f"u64 ea={self.ea(ins)};" if any(ins.op_kind(i) == K.MEMORY for i in range(ins.op_count)) and name not in NO_EA else ""
        return "{" + pre + body + "}"

    # ---- data movement ---------------------------------------------------------
    def i_mov(self, ins, fn):
        w = self.width(ins, 0)
        return self.wr(ins, 0, self.rd(ins, 1, w), w)

    def i_movzx(self, ins, fn):
        return self.wr(ins, 0, self.rd(ins, 1))

    def i_movsx(self, ins, fn):
        sw = self.width(ins, 1)
        return self.wr(ins, 0, f"(s64)({ST[sw]})({self.rd(ins, 1)})")
    i_movsxd = i_movsx

    def i_lea(self, ins, fn):
        return self.wr(ins, 0, self.ea(ins))

    def i_xchg(self, ins, fn):
        w = self.width(ins, 0)
        if ins.op_kind(0) == K.MEMORY or ins.op_kind(1) == K.MEMORY:
            mi, ri = (0, 1) if ins.op_kind(0) == K.MEMORY else (1, 0)
            return f"{{{UT[w]} o=__atomic_exchange_n(({UT[w]}*)(uintptr_t)ea,{self.rd(ins, ri)},__ATOMIC_SEQ_CST);{self.wr(ins, ri, 'o')}}}"
        a, b = self.rd(ins, 0), self.rd(ins, 1)
        return f"{{{UT[w]} t0={a},t1={b};{self.wr(ins, 0, 't1')}{self.wr(ins, 1, 't0')}}}"

    def i_push(self, ins, fn):
        v = self.rd(ins, 0, 64) if ins.op_kind(0) != K.MEMORY else "R64(ea)"
        return f"{{u64 v={v};rsp-=8;W64(rsp,v);}}"

    def i_pop(self, ins, fn):
        if ins.op_kind(0) == K.MEMORY:
            return "{u64 v=R64(rsp);rsp+=8;W64(ea,v);}"
        return f"{{u64 v=R64(rsp);rsp+=8;{self.wr(ins, 0, 'v')}}}"

    def i_leave(self, ins, fn):
        return "rsp=rbp;rbp=R64(rsp);rsp+=8;"

    def i_cbw(self, ins, fn):  return self.reg_w(R.AX, "(s16)(s8)rax")
    def i_cwde(self, ins, fn): return self.reg_w(R.EAX, "(s32)(s16)rax")
    def i_cdqe(self, ins, fn): return "rax=(u64)(s64)(s32)rax;"
    def i_cwd(self, ins, fn):  return self.reg_w(R.DX, "((s16)rax<0)?0xffff:0")
    def i_cdq(self, ins, fn):  return "rdx=((s32)rax<0)?0xffffffffull:0;"
    def i_cqo(self, ins, fn):  return "rdx=((s64)rax<0)?~0ull:0;"

    def i_bswap(self, ins, fn):
        w = self.width(ins, 0)
        return self.wr(ins, 0, f"__builtin_bswap{w}({self.rd(ins, 0)})")

    def i_nop(self, ins, fn): return ""
    i_pause = i_nop
    i_prefetcht0 = i_prefetcht1 = i_prefetcht2 = i_prefetchnta = i_prefetchw = i_nop
    def i_cld(self, ins, fn): return ""   # DF is always clear in this model (Windows ABI)
    def i_stmxcsr(self, ins, fn): return "W32(ea,c->mxcsr);"
    def i_ldmxcsr(self, ins, fn): return "c->mxcsr=R32(ea);"   # rounding modes other than nearest are not emulated

    def i_mfence(self, ins, fn): return "__atomic_thread_fence(__ATOMIC_SEQ_CST);"
    i_lfence = i_sfence = i_mfence

    # ---- integer ALU -----------------------------------------------------------
    def alu(self, ins, op, flags):
        w = self.width(ins, 0)
        T = UT[w]
        a, b = self.rd(ins, 0, w), self.rd(ins, 1, w)
        if ins.has_lock_prefix:
            fetch = {"+": "add", "-": "sub", "&": "and", "|": "or", "^": "xor"}[op]
            s = f"{T} a=__atomic_fetch_{fetch}(({T}*)(uintptr_t)ea,{b},__ATOMIC_SEQ_CST),b={b},r=({T})(a{op}b);"
            return "{" + s + flags(w, "a", "b", "r") + "}"
        s = f"{T} a={a},b={b},r=({T})(a{op}b);"
        return "{" + s + flags(w, "a", "b", "r") + self.wr(ins, 0, "r", w) + "}"

    def i_add(self, ins, fn): return self.alu(ins, "+", self.f_add)
    def i_sub(self, ins, fn): return self.alu(ins, "-", self.f_sub)
    def i_and(self, ins, fn): return self.alu(ins, "&", lambda w, a, b, r: self.f_logic(w, r))
    def i_or(self, ins, fn):  return self.alu(ins, "|", lambda w, a, b, r: self.f_logic(w, r))

    def i_xor(self, ins, fn):
        if ins.op_kind(0) == K.REGISTER and ins.op_kind(1) == K.REGISTER and ins.op_register(0) == ins.op_register(1):
            return self.wr(ins, 0, "0") + "CF=0;OF=0;ZF=1;SF=0;PF=1;"
        return self.alu(ins, "^", lambda w, a, b, r: self.f_logic(w, r))

    def i_cmp(self, ins, fn):
        w = self.width(ins, 0)
        T = UT[w]
        return f"{{{T} a={self.rd(ins, 0, w)},b={self.rd(ins, 1, w)},r=({T})(a-b);{self.f_sub(w, 'a', 'b', 'r')}}}"

    def i_test(self, ins, fn):
        w = self.width(ins, 0)
        T = UT[w]
        return f"{{{T} r=({T})({self.rd(ins, 0, w)}&{self.rd(ins, 1, w)});{self.f_logic(w, 'r')}}}"

    def i_adc(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        s = (f"{{{T} a={self.rd(ins, 0, w)},b={self.rd(ins, 1, w)},ci=CF,r=({T})(a+b+ci);"
             f"CF=(r<a)||(ci&&r==a);ZF=r==0;SF=(({ST[w]})r)<0;OF=(({ST[w]})((a^r)&(b^r)))<0;PF=rc_parity(r);")
        return s + self.wr(ins, 0, "r", w) + "}"

    def i_sbb(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        s = (f"{{{T} a={self.rd(ins, 0, w)},b={self.rd(ins, 1, w)},ci=CF,r=({T})(a-b-ci);"
             f"CF=(a<b)||(ci&&a==b);ZF=r==0;SF=(({ST[w]})r)<0;OF=(({ST[w]})((a^b)&(a^r)))<0;PF=rc_parity(r);")
        return s + self.wr(ins, 0, "r", w) + "}"

    def i_inc(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        if ins.has_lock_prefix:
            return (f"{{{T} a=__atomic_fetch_add(({T}*)(uintptr_t)ea,1,__ATOMIC_SEQ_CST),r=({T})(a+1);"
                    f"ZF=r==0;SF=(({ST[w]})r)<0;OF=r=={hex(1 << (w - 1))};PF=rc_parity(r);}}")
        return (f"{{{T} a={self.rd(ins, 0, w)},r=({T})(a+1);ZF=r==0;SF=(({ST[w]})r)<0;"
                f"OF=r=={hex(1 << (w - 1))};PF=rc_parity(r);{self.wr(ins, 0, 'r', w)}}}")

    def i_dec(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        if ins.has_lock_prefix:
            return (f"{{{T} a=__atomic_fetch_sub(({T}*)(uintptr_t)ea,1,__ATOMIC_SEQ_CST),r=({T})(a-1);"
                    f"ZF=r==0;SF=(({ST[w]})r)<0;OF=a=={hex(1 << (w - 1))};PF=rc_parity(r);}}")
        return (f"{{{T} a={self.rd(ins, 0, w)},r=({T})(a-1);ZF=r==0;SF=(({ST[w]})r)<0;"
                f"OF=a=={hex(1 << (w - 1))};PF=rc_parity(r);{self.wr(ins, 0, 'r', w)}}}")

    def i_neg(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        return (f"{{{T} a={self.rd(ins, 0, w)},r=({T})(0-a);CF=a!=0;ZF=r==0;SF=(({ST[w]})r)<0;"
                f"OF=a=={hex(1 << (w - 1))};PF=rc_parity(r);{self.wr(ins, 0, 'r', w)}}}")

    def i_not(self, ins, fn):
        w = self.width(ins, 0)
        return self.wr(ins, 0, f"~{self.rd(ins, 0, w)}", w)

    # ---- shifts and rotates ----------------------------------------------------
    def shift_count(self, ins, w) -> str:
        cnt = self.rd(ins, 1, 8) if ins.op_count > 1 else "1"
        return f"(({cnt})&{63 if w == 64 else 31})"

    def i_shl(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        return (f"{{{T} a={self.rd(ins, 0, w)};unsigned n={self.shift_count(ins, w)};if(n){{{T} r=({T})((u64)a<<n);"
                f"CF=(n<={w})?(((u64)a>>({w}-n))&1):0;OF=((r>>{w - 1})&1)^CF;ZF=r==0;SF=(({ST[w]})r)<0;PF=rc_parity(r);"
                f"{self.wr(ins, 0, 'r', w)}}}}}")
    i_sal = i_shl

    def i_shr(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        return (f"{{{T} a={self.rd(ins, 0, w)};unsigned n={self.shift_count(ins, w)};if(n){{{T} r=({T})((u64)a>>n);"
                f"CF=((u64)a>>(n-1))&1;OF=(a>>{w - 1})&1;ZF=r==0;SF=(({ST[w]})r)<0;PF=rc_parity(r);"
                f"{self.wr(ins, 0, 'r', w)}}}}}")

    def i_sar(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]; S = ST[w]
        return (f"{{{S} a=({S}){self.rd(ins, 0, w)};unsigned n={self.shift_count(ins, w)};if(n){{{T} r=({T})(a>>(n>={w}?{w - 1}:n));"
                f"CF=(a>>((n-1)>={w}?{w - 1}:(n-1)))&1;OF=0;ZF=r==0;SF=(({S})r)<0;PF=rc_parity(r);"
                f"{self.wr(ins, 0, 'r', w)}}}}}")

    def i_rol(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        return (f"{{{T} a={self.rd(ins, 0, w)};unsigned n={self.shift_count(ins, w)}%{w};unsigned n0={self.shift_count(ins, w)};"
                f"if(n0){{{T} r=n?({T})((a<<n)|(a>>({w}-n))):a;CF=r&1;OF=((r>>{w - 1})&1)^CF;{self.wr(ins, 0, 'r', w)}}}}}")

    def i_ror(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        return (f"{{{T} a={self.rd(ins, 0, w)};unsigned n={self.shift_count(ins, w)}%{w};unsigned n0={self.shift_count(ins, w)};"
                f"if(n0){{{T} r=n?({T})((a>>n)|(a<<({w}-n))):a;CF=(r>>{w - 1})&1;OF=CF^((r>>{w - 2})&1);{self.wr(ins, 0, 'r', w)}}}}}")

    def i_shld(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        cnt = self.rd(ins, 2, 8)
        return (f"{{{T} a={self.rd(ins, 0, w)},b={self.rd(ins, 1, w)};unsigned n=({cnt})&{63 if w == 64 else 31};"
                f"if(n){{{T} r=({T})((a<<n)|(b>>({w}-n)));CF=(a>>({w}-n))&1;ZF=r==0;SF=(({ST[w]})r)<0;PF=rc_parity(r);OF=((r^a)>>{w - 1})&1;"
                f"{self.wr(ins, 0, 'r', w)}}}}}")

    def i_shrd(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        cnt = self.rd(ins, 2, 8)
        return (f"{{{T} a={self.rd(ins, 0, w)},b={self.rd(ins, 1, w)};unsigned n=({cnt})&{63 if w == 64 else 31};"
                f"if(n){{{T} r=({T})((a>>n)|(b<<({w}-n)));CF=(a>>(n-1))&1;ZF=r==0;SF=(({ST[w]})r)<0;PF=rc_parity(r);OF=((r^a)>>{w - 1})&1;"
                f"{self.wr(ins, 0, 'r', w)}}}}}")

    # ---- bit operations --------------------------------------------------------
    def bt_common(self, ins, op):
        w = self.width(ins, 0); T = UT[w]
        if ins.op_kind(0) == K.MEMORY and ins.op_kind(1) == K.REGISTER:
            raise Unsupported("bt mem,reg (bit string)")
        s = f"{{{T} a={self.rd(ins, 0, w)};unsigned n=({self.rd(ins, 1, 8 if ins.op_kind(1) != K.REGISTER else None)})&{w - 1};CF=(a>>n)&1;"
        if op:
            s += self.wr(ins, 0, f"a{op}", w)
        return s + "}"

    def i_bt(self, ins, fn):  return self.bt_common(ins, None)
    def i_bts(self, ins, fn): return self.bt_common(ins, f"|(({UT[self.width(ins,0)]})1<<n)")
    def i_btr(self, ins, fn): return self.bt_common(ins, f"&~(({UT[self.width(ins,0)]})1<<n)")
    def i_btc(self, ins, fn): return self.bt_common(ins, f"^(({UT[self.width(ins,0)]})1<<n)")

    def i_bsf(self, ins, fn):
        w = self.width(ins, 0)
        return f"{{u64 s=(u64){self.rd(ins, 1, w)};ZF=s==0;if(s){{{self.wr(ins, 0, '__builtin_ctzll(s)', w)}}}}}"

    def i_bsr(self, ins, fn):
        w = self.width(ins, 0)
        return f"{{u64 s=(u64){self.rd(ins, 1, w)};ZF=s==0;if(s){{{self.wr(ins, 0, '63-__builtin_clzll(s)', w)}}}}}"

    def i_tzcnt(self, ins, fn):
        w = self.width(ins, 0)
        return f"{{u64 s=(u64){self.rd(ins, 1, w)};u64 r=s?__builtin_ctzll(s):{w};CF=s==0;ZF=r==0;{self.wr(ins, 0, 'r', w)}}}"

    def i_lzcnt(self, ins, fn):
        w = self.width(ins, 0)
        return f"{{u64 s=(u64){self.rd(ins, 1, w)};u64 r=s?(__builtin_clzll(s)-{64 - w}):{w};CF=s==0;ZF=r==0;{self.wr(ins, 0, 'r', w)}}}"

    def i_popcnt(self, ins, fn):
        w = self.width(ins, 0)
        return f"{{u64 r=__builtin_popcountll((u64){self.rd(ins, 1, w)});CF=0;OF=0;SF=0;PF=0;ZF=r==0;{self.wr(ins, 0, 'r', w)}}}"

    # ---- multiply and divide ---------------------------------------------------
    def i_imul(self, ins, fn):
        if ins.op_count == 1:
            w = self.width(ins, 0)
            src = self.rd(ins, 0, w)
            if w == 64:
                return f"{{s128 p=(s128)(s64)rax*(s64){src};rax=(u64)p;rdx=(u64)(p>>64);CF=OF=(p!=(s128)(s64)rax);}}"
            if w == 32:
                return f"{{s64 p=(s64)(s32)rax*(s32){src};rax=(u32)p;rdx=(u32)((u64)p>>32);CF=OF=(p!=(s64)(s32)p);}}"
            if w == 16:
                return f"{{s32 p=(s32)(s16)rax*(s16){src};{self.reg_w(R.AX, 'p')}{self.reg_w(R.DX, 'p>>16')}CF=OF=(p!=(s32)(s16)p);}}"
            return f"{{s16 p=(s16)(s8)rax*(s8){src};{self.reg_w(R.AX, 'p')}CF=OF=(p!=(s16)(s8)p);}}"
        w = self.width(ins, 0); S = ST[w]
        a = self.rd(ins, 1, w) if ins.op_count == 3 else self.rd(ins, 0, w)
        b = self.rd(ins, 2, w) if ins.op_count == 3 else self.rd(ins, 1, w)
        return f"{{{S} r;CF=OF=__builtin_mul_overflow(({S}){a},({S}){b},&r);ZF=r==0;SF=r<0;{self.wr(ins, 0, 'r', w)}}}"

    def i_mul(self, ins, fn):
        w = self.width(ins, 0)
        src = self.rd(ins, 0, w)
        if w == 64:
            return f"{{u128 p=(u128)rax*(u64){src};rax=(u64)p;rdx=(u64)(p>>64);CF=OF=rdx!=0;}}"
        if w == 32:
            return f"{{u64 p=(u64)(u32)rax*(u32){src};rax=(u32)p;rdx=(u32)(p>>32);CF=OF=(p>>32)!=0;}}"
        if w == 16:
            return f"{{u32 p=(u32)(u16)rax*(u16){src};{self.reg_w(R.AX, 'p')}{self.reg_w(R.DX, 'p>>16')}CF=OF=(p>>16)!=0;}}"
        return f"{{u16 p=(u16)(u8)rax*(u8){src};{self.reg_w(R.AX, 'p')}CF=OF=(p>>8)!=0;}}"

    def i_div(self, ins, fn):
        w = self.width(ins, 0)
        src = self.rd(ins, 0, w)
        chk = f"if(!d)rc_trap(c,{hex(ins.ip)}ull,\"divide by zero\");"
        if w == 64:
            return f"{{u64 d={src};{chk}u128 n=((u128)rdx<<64)|rax;rax=(u64)(n/d);rdx=(u64)(n%d);}}"
        if w == 32:
            return f"{{u32 d={src};{chk}u64 n=((u64)(u32)rdx<<32)|(u32)rax;rax=(u32)(n/d);rdx=(u32)(n%d);}}"
        raise Unsupported(f"div{w}")

    def i_idiv(self, ins, fn):
        w = self.width(ins, 0)
        src = self.rd(ins, 0, w)
        chk = f"if(!d)rc_trap(c,{hex(ins.ip)}ull,\"divide by zero\");"
        if w == 64:
            return f"{{s64 d=(s64){src};{chk}s128 n=(s128)(((u128)rdx<<64)|rax);rax=(u64)(s64)(n/d);rdx=(u64)(s64)(n%d);}}"
        if w == 32:
            return f"{{s32 d=(s32){src};{chk}s64 n=(s64)(((u64)(u32)rdx<<32)|(u32)rax);rax=(u32)(s32)(n/d);rdx=(u32)(s32)(n%d);}}"
        raise Unsupported(f"idiv{w}")

    # ---- conditional -----------------------------------------------------------
    def i_setcc(self, ins, fn):
        return self.wr(ins, 0, f"({COND[ins.condition_code]})?1:0", 8)

    def i_cmovcc(self, ins, fn):
        w = self.width(ins, 0)
        cur = self.rd(ins, 0, w)
        return self.wr(ins, 0, f"({COND[ins.condition_code]})?{self.rd(ins, 1, w)}:{cur}", w)

    # ---- atomics -----------------------------------------------------------------
    def i_cmpxchg(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        acc = self.reg_r({8: R.AL, 16: R.AX, 32: R.EAX, 64: R.RAX}[w])
        if ins.op_kind(0) != K.MEMORY:
            raise Unsupported("cmpxchg reg")
        return (f"{{{T} e={acc},d={self.rd(ins, 1, w)},a=e;int ok=__atomic_compare_exchange_n(({T}*)(uintptr_t)ea,&e,d,0,__ATOMIC_SEQ_CST,__ATOMIC_SEQ_CST);"
                f"{T} r=({T})(a-e);{self.f_sub(w, 'a', 'e', 'r')}ZF=ok;"
                f"if(!ok){{{self.reg_w({8: R.AL, 16: R.AX, 32: R.EAX, 64: R.RAX}[w], 'e')}}}}}")

    def i_cmpxchg16b(self, ins, fn):
        # the guest aligns the operand to 16 bytes, as the instruction requires
        rax, rdx, rbx, rcx = (self.reg_r(r) for r in (R.RAX, R.RDX, R.RBX, R.RCX))
        return (f"{{u128 e=((u128){rdx}<<64)|{rax},n=((u128){rcx}<<64)|{rbx};"
                f"u128 o=__sync_val_compare_and_swap((u128*)(uintptr_t)ea,e,n);ZF=(o==e);"
                f"if(o!=e){{{self.reg_w(R.RAX, '(u64)o')}{self.reg_w(R.RDX, '(u64)(o>>64)')}}}}}")

    def i_xadd(self, ins, fn):
        w = self.width(ins, 0); T = UT[w]
        b = self.rd(ins, 1, w)
        if ins.op_kind(0) == K.MEMORY:
            core = f"{T} b={b},a=__atomic_fetch_add(({T}*)(uintptr_t)ea,b,__ATOMIC_SEQ_CST),r=({T})(a+b);"
            return "{" + core + self.f_add(w, "a", "b", "r") + self.wr(ins, 1, "a", w) + "}"
        core = f"{T} a={self.rd(ins, 0, w)},b={b},r=({T})(a+b);"
        return "{" + core + self.f_add(w, "a", "b", "r") + self.wr(ins, 1, "a", w) + self.wr(ins, 0, "r", w) + "}"

    # ---- string instructions (DF assumed clear, as the Windows ABI requires) ----
    def i_stosb(self, ins, fn): return self.stos(ins, 8)
    def i_stosw(self, ins, fn): return self.stos(ins, 16)
    def i_stosd(self, ins, fn): return self.stos(ins, 32)
    def i_stosq(self, ins, fn): return self.stos(ins, 64)

    def stos(self, ins, w):
        n = w // 8
        val = "rax" if w == 64 else f"({UT[w]})rax"
        one = f"W{w}(rdi,{val});rdi+={n};"
        if ins.has_rep_prefix:
            if w == 8:
                return "if(rcx){memset((void*)(uintptr_t)rdi,(u8)rax,rcx);rdi+=rcx;rcx=0;}"
            return f"while(rcx){{{one}rcx--;}}"
        return one

    def i_movsb(self, ins, fn): return self.movs(ins, 8)
    def i_movsw(self, ins, fn): return self.movs(ins, 16)
    def i_movsq(self, ins, fn): return self.movs(ins, 64)

    def i_movsd(self, ins, fn):
        if ins.op_count == 0 or ins.op_kind(0) not in (K.REGISTER, K.MEMORY) or ins.is_string_instruction:
            return self.movs(ins, 32)
        return self.sse_movs(ins, 64)   # SSE2 movsd xmm

    def movs(self, ins, w):
        n = w // 8
        one = f"W{w}(rdi,R{w}(rsi));rdi+={n};rsi+={n};"
        if ins.has_rep_prefix:
            return f"while(rcx){{{one}rcx--;}}"
        return one

    # ---- control flow ------------------------------------------------------------
    def i_jmp(self, ins, fn):
        if ins.op0_kind == K.NEAR_BRANCH64:
            return fn.goto(ins.near_branch_target)
        t = self.rd(ins, 0, 64) if ins.op_kind(0) != K.MEMORY else "R64(ea)"
        tbl = fn.prog.jtables.get(ins.ip)
        if tbl:
            # targets in another function (a chained chunk) are left by a tail call
            cases = "".join(f"case {va - self.img.base:#x}:{fn.goto(va)}" for va in sorted(set(tbl))
                            if va in fn.instrs or va in fn.prog.seeds)
            return f"{{u64 t={t};switch(t-IMG(0)){{{cases}default:break;}}{fn.pass_flags(31)}SPILL();return rc_jump(c,t);}}"
        # looks like a jump table (add R,base just before) that wasn't recovered?
        if ins.op0_kind == K.REGISTER:
            for back in range(2, 9):
                prev = fn.instrs.get(ins.ip - back)
                if prev is not None and prev.next_ip == ins.ip:
                    if prev.mnemonic == M.ADD and prev.op0_kind == K.REGISTER and prev.op1_kind == K.REGISTER and \
                            RX.full_register(prev.op0_register) == RX.full_register(ins.op0_register):
                        self.unrecovered_tables.add(ins.ip)
                    break
        return f"{{u64 t={t};{fn.pass_flags(31)}SPILL();return rc_jump(c,t);}}"

    def i_jcc(self, ins, fn):
        return f"if({COND[ins.condition_code]}){{{fn.goto(ins.near_branch_target)}}}"

    def i_call(self, ins, fn):
        if ins.op0_kind == K.NEAR_BRANCH64:
            t = ins.near_branch_target
            if not self.img.is_code(t):
                return f"rc_trap(c,{ins.ip:#x}ull,\"call outside code\");"
            return self.call_seq(ins, f"IMG({t - self.img.base:#x})", fn.direct(t), fn)
        t = self.rd(ins, 0, 64) if ins.op_kind(0) != K.MEMORY else "R64(ea)"
        return "{u64 t=" + t + ";" + self.call_seq(ins, "t", None, fn) + "}"

    def i_ret(self, ins, fn):
        extra = ins.immediate(0) if ins.op_count else 0
        return f"rsp+={8 + extra};SPILL();return 0;"

    def i_int3(self, ins, fn):
        return f"rc_trap(c,{hex(ins.ip)}ull,\"int3\");"

    def i_ud2(self, ins, fn):
        return f"rc_trap(c,{hex(ins.ip)}ull,\"ud2\");"

    # ---- SSE: moves ----------------------------------------------------------------
    def xr(self, ins, i) -> str:
        """Read an xmm/m128 operand as X128."""
        k = ins.op_kind(i)
        if k == K.REGISTER:
            return self.reg_r(ins.op_register(i))
        return "R128(ea)"

    def xreg(self, ins, i) -> str:
        if ins.op_kind(i) != K.REGISTER or not RX.is_xmm(ins.op_register(i)):
            raise Unsupported("expected xmm register")
        return self.reg_r(ins.op_register(i))

    def i_movaps(self, ins, fn):
        if ins.op_kind(0) == K.MEMORY:
            return f"W128(ea,{self.xr(ins, 1)});"
        return f"{self.xreg(ins, 0)}={self.xr(ins, 1)};"
    i_movups = i_movapd = i_movupd = i_movdqa = i_movdqu = i_lddqu = i_movntps = i_movntdq = i_movaps

    def sse_movs(self, ins, w):
        lane = "f" if w == 32 else "g"
        idx = "d" if w == 32 else "q"
        if ins.op_kind(0) == K.MEMORY:
            return f"W{w}(ea,{self.xreg(ins, 1)}.{idx}[0]);"
        d = self.xreg(ins, 0)
        if ins.op_kind(1) == K.MEMORY:
            return f"{d}=(X128){{0}};{d}.{idx}[0]=R{w}(ea);"
        return f"{d}.{idx}[0]={self.xreg(ins, 1)}.{idx}[0];"

    def i_movss(self, ins, fn): return self.sse_movs(ins, 32)

    def i_movd(self, ins, fn):
        return self.movdq(ins, 32)

    def i_movq(self, ins, fn):
        return self.movdq(ins, 64)

    def movdq(self, ins, w):
        k0, k1 = ins.op_kind(0), ins.op_kind(1)
        idx = "d" if w == 32 else "q"
        if k0 == K.REGISTER and RX.is_xmm(ins.op_register(0)):
            d = self.reg_r(ins.op_register(0))
            if k1 == K.REGISTER and RX.is_xmm(ins.op_register(1)):
                return f"{{X128 s={self.reg_r(ins.op_register(1))};{d}=(X128){{0}};{d}.q[0]=s.q[0];}}"
            return f"{{u64 v=(u64){self.rd(ins, 1, w)};{d}=(X128){{0}};{d}.{idx}[0]=v;}}"
        s = self.xreg(ins, 1)
        return self.wr(ins, 0, f"{s}.{idx}[0]", w)

    def i_movlps(self, ins, fn):
        if ins.op_kind(0) == K.MEMORY:
            return f"W64(ea,{self.xreg(ins, 1)}.q[0]);"
        return f"{self.xreg(ins, 0)}.q[0]=R64(ea);"
    i_movlpd = i_movlps

    def i_movhps(self, ins, fn):
        if ins.op_kind(0) == K.MEMORY:
            return f"W64(ea,{self.xreg(ins, 1)}.q[1]);"
        return f"{self.xreg(ins, 0)}.q[1]=R64(ea);"
    i_movhpd = i_movhps

    def i_movlhps(self, ins, fn): return f"{self.xreg(ins, 0)}.q[1]={self.xreg(ins, 1)}.q[0];"
    def i_movhlps(self, ins, fn): return f"{self.xreg(ins, 0)}.q[0]={self.xreg(ins, 1)}.q[1];"

    # ---- SSE: arithmetic -----------------------------------------------------------
    def scalar(self, ins, w, expr):
        """dst.lane0 = expr(a, b) for ss/sd forms; upper lanes kept."""
        lane = "f" if w == 32 else "g"
        T = "float" if w == 32 else "double"
        d = self.xreg(ins, 0)
        src = f"R{w}(ea)" if ins.op_kind(1) == K.MEMORY else None
        b = (f"({{u{w} t={src};{T} v;memcpy(&v,&t,{w // 8});v;}})" if src else f"{self.xreg(ins, 1)}.{lane}[0]")
        return f"{{{T} a={d}.{lane}[0],b={b};{d}.{lane}[0]={expr};}}"

    def packed(self, ins, w, expr):
        lane = "f" if w == 32 else "g"
        n = 4 if w == 32 else 2
        d = self.xreg(ins, 0)
        return (f"{{X128 A={d},B={self.xr(ins, 1)};for(int i=0;i<{n};i++){{{'float' if w == 32 else 'double'} a=A.{lane}[i],b=B.{lane}[i];"
                f"A.{lane}[i]={expr};}}{d}=A;}}")

    def i_addss(self, ins, fn): return self.scalar(ins, 32, "a+b")
    def i_subss(self, ins, fn): return self.scalar(ins, 32, "a-b")
    def i_mulss(self, ins, fn): return self.scalar(ins, 32, "a*b")
    def i_divss(self, ins, fn): return self.scalar(ins, 32, "a/b")
    def i_minss(self, ins, fn): return self.scalar(ins, 32, "rc_minf(a,b)")
    def i_maxss(self, ins, fn): return self.scalar(ins, 32, "rc_maxf(a,b)")
    def i_sqrtss(self, ins, fn): return self.scalar(ins, 32, "sqrtf(b)")
    def i_addsd(self, ins, fn): return self.scalar(ins, 64, "a+b")
    def i_subsd(self, ins, fn): return self.scalar(ins, 64, "a-b")
    def i_mulsd(self, ins, fn): return self.scalar(ins, 64, "a*b")
    def i_divsd(self, ins, fn): return self.scalar(ins, 64, "a/b")
    def i_minsd(self, ins, fn): return self.scalar(ins, 64, "rc_mind(a,b)")
    def i_maxsd(self, ins, fn): return self.scalar(ins, 64, "rc_maxd(a,b)")
    def i_sqrtsd(self, ins, fn): return self.scalar(ins, 64, "sqrt(b)")
    def i_addps(self, ins, fn): return self.packed(ins, 32, "a+b")
    def i_subps(self, ins, fn): return self.packed(ins, 32, "a-b")
    def i_mulps(self, ins, fn): return self.packed(ins, 32, "a*b")
    def i_divps(self, ins, fn): return self.packed(ins, 32, "a/b")
    def i_minps(self, ins, fn): return self.packed(ins, 32, "rc_minf(a,b)")
    def i_maxps(self, ins, fn): return self.packed(ins, 32, "rc_maxf(a,b)")
    def i_sqrtps(self, ins, fn): return self.packed(ins, 32, "sqrtf(b)")
    def i_addpd(self, ins, fn): return self.packed(ins, 64, "a+b")
    def i_subpd(self, ins, fn): return self.packed(ins, 64, "a-b")
    def i_mulpd(self, ins, fn): return self.packed(ins, 64, "a*b")
    def i_divpd(self, ins, fn): return self.packed(ins, 64, "a/b")

    def i_sqrtpd(self, ins, fn): return self.packed(ins, 64, "sqrt(b)")

    def i_cvttpd2dq(self, ins, fn):
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)},A={{0}};A.sd[0]=rc_cvtt_f64_i32(B.g[0]);A.sd[1]=rc_cvtt_f64_i32(B.g[1]);{d}=A;}}"

    def i_cvtpd2dq(self, ins, fn):   # rounds as MXCSR says (the host rounding mode)
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)},A={{0}};A.sd[0]=rc_cvt_f64_i32(B.g[0]);A.sd[1]=rc_cvt_f64_i32(B.g[1]);{d}=A;}}"

    def i_cvtps2dq(self, ins, fn):
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)};for(int i=0;i<4;i++)B.sd[i]=rc_cvt_f64_i32(B.f[i]);{d}=B;}}"

    def i_cmppd(self, ins, fn):
        p = ins.immediate(2)
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},B={self.xr(ins, 1)};for(int i=0;i<2;i++)A.q[i]=rc_fcmp(A.g[i],B.g[i],{p})?~0ull:0;{d}=A;}}"

    def i_roundss(self, ins, fn): return self.scalar(ins, 32, f"(float)rc_roundd(b,{ins.immediate(2)})")
    def i_roundsd(self, ins, fn): return self.scalar(ins, 64, f"rc_roundd(b,{ins.immediate(2)})")
    def i_roundps(self, ins, fn):
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)};for(int i=0;i<4;i++)B.f[i]=(float)rc_roundd(B.f[i],{ins.immediate(2)});{d}=B;}}"

    # ---- SSE: bitwise ------------------------------------------------------------------
    def bitwise(self, ins, expr):
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},B={self.xr(ins, 1)};A.q[0]={expr.format(i=0)};A.q[1]={expr.format(i=1)};{d}=A;}}"

    def i_andps(self, ins, fn):
        return self.bitwise(ins, "A.q[{i}]&B.q[{i}]")
    i_andpd = i_pand = i_andps

    def i_andnps(self, ins, fn):
        return self.bitwise(ins, "~A.q[{i}]&B.q[{i}]")
    i_andnpd = i_pandn = i_andnps

    def i_orps(self, ins, fn):
        return self.bitwise(ins, "A.q[{i}]|B.q[{i}]")
    i_orpd = i_por = i_orps

    def i_xorps(self, ins, fn):
        if ins.op_kind(1) == K.REGISTER and ins.op_register(0) == ins.op_register(1):
            return f"{self.xreg(ins, 0)}=(X128){{0}};"
        return self.bitwise(ins, "A.q[{i}]^B.q[{i}]")
    i_xorpd = i_pxor = i_xorps

    # ---- SSE: compare ------------------------------------------------------------------
    def comis(self, ins, w):
        lane = "f" if w == 32 else "g"
        T = "float" if w == 32 else "double"
        b = (f"({{u{w} t=R{w}(ea);{T} v;memcpy(&v,&t,{w // 8});v;}})" if ins.op_kind(1) == K.MEMORY
             else f"{self.xreg(ins, 1)}.{lane}[0]")
        return (f"{{{T} a={self.xreg(ins, 0)}.{lane}[0],b={b};int un=(a!=a)||(b!=b);"
                f"ZF=un||a==b;PF=un;CF=un||a<b;OF=0;SF=0;}}")

    def i_comiss(self, ins, fn): return self.comis(ins, 32)
    def i_ucomiss(self, ins, fn): return self.comis(ins, 32)
    def i_comisd(self, ins, fn): return self.comis(ins, 64)
    def i_ucomisd(self, ins, fn): return self.comis(ins, 64)

    def i_cmpss(self, ins, fn):
        p = ins.immediate(2)
        d = self.xreg(ins, 0)
        b = "({u32 t=R32(ea);float v;memcpy(&v,&t,4);v;})" if ins.op_kind(1) == K.MEMORY else f"{self.xreg(ins, 1)}.f[0]"
        return f"{{float b={b};{d}.d[0]=rc_fcmp({d}.f[0],b,{p})?~0u:0;}}"

    def i_cmpsd(self, ins, fn):
        if ins.op_count < 3:
            raise Unsupported("cmpsd (string)")
        p = ins.immediate(2)
        d = self.xreg(ins, 0)
        b = "({u64 t=R64(ea);double v;memcpy(&v,&t,8);v;})" if ins.op_kind(1) == K.MEMORY else f"{self.xreg(ins, 1)}.g[0]"
        return f"{{double b={b};{d}.q[0]=rc_fcmp({d}.g[0],b,{p})?~0ull:0;}}"

    def i_cmpps(self, ins, fn):
        p = ins.immediate(2)
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},B={self.xr(ins, 1)};for(int i=0;i<4;i++)A.d[i]=rc_fcmp(A.f[i],B.f[i],{p})?~0u:0;{d}=A;}}"

    # ---- SSE: conversions --------------------------------------------------------------
    def i_cvtsi2ss(self, ins, fn):
        w = self.width(ins, 1)
        return f"{self.xreg(ins, 0)}.f[0]=(float)({ST[w]}){self.rd(ins, 1, w)};"

    def i_cvtsi2sd(self, ins, fn):
        w = self.width(ins, 1)
        return f"{self.xreg(ins, 0)}.g[0]=(double)({ST[w]}){self.rd(ins, 1, w)};"

    def cvt_to_int(self, ins, w_src, trunc):
        w = self.width(ins, 0)
        lane = "f" if w_src == 32 else "g"
        src = (f"({{u{w_src} t=R{w_src}(ea);{'float' if w_src == 32 else 'double'} v;memcpy(&v,&t,{w_src // 8});v;}})"
               if ins.op_kind(1) == K.MEMORY else f"{self.xreg(ins, 1)}.{lane}[0]")
        fnn = f"rc_{'cvtt' if trunc else 'cvt'}_f64_i{w}"
        return self.wr(ins, 0, f"{fnn}((double){src})", w)

    def i_cvttss2si(self, ins, fn): return self.cvt_to_int(ins, 32, True)
    def i_cvttsd2si(self, ins, fn): return self.cvt_to_int(ins, 64, True)
    def i_cvtss2si(self, ins, fn): return self.cvt_to_int(ins, 32, False)
    def i_cvtsd2si(self, ins, fn): return self.cvt_to_int(ins, 64, False)

    def i_cvtss2sd(self, ins, fn):
        src = "({u32 t=R32(ea);float v;memcpy(&v,&t,4);v;})" if ins.op_kind(1) == K.MEMORY else f"{self.xreg(ins, 1)}.f[0]"
        return f"{self.xreg(ins, 0)}.g[0]=(double){src};"

    def i_cvtsd2ss(self, ins, fn):
        src = "({u64 t=R64(ea);double v;memcpy(&v,&t,8);v;})" if ins.op_kind(1) == K.MEMORY else f"{self.xreg(ins, 1)}.g[0]"
        return f"{self.xreg(ins, 0)}.f[0]=(float){src};"

    def i_cvtdq2ps(self, ins, fn):
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)};for(int i=0;i<4;i++)B.f[i]=(float)B.sd[i];{d}=B;}}"

    def i_cvttps2dq(self, ins, fn):
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)};for(int i=0;i<4;i++)B.sd[i]=rc_cvtt_f64_i32(B.f[i]);{d}=B;}}"

    def i_cvtps2pd(self, ins, fn):
        d = self.xreg(ins, 0)
        src = "R128(ea)" if ins.op_kind(1) == K.MEMORY else self.xreg(ins, 1)
        return f"{{X128 B={src},A;A.g[0]=B.f[0];A.g[1]=B.f[1];{d}=A;}}"

    def i_cvtpd2ps(self, ins, fn):
        d = self.xreg(ins, 0)
        return f"{{X128 B={self.xr(ins, 1)},A={{0}};A.f[0]=(float)B.g[0];A.f[1]=(float)B.g[1];{d}=A;}}"

    def i_cvtdq2pd(self, ins, fn):
        d = self.xreg(ins, 0)
        src = "R128(ea)" if ins.op_kind(1) == K.MEMORY else self.xreg(ins, 1)
        return f"{{X128 B={src},A;A.g[0]=B.sd[0];A.g[1]=B.sd[1];{d}=A;}}"

    # ---- SSE: shuffles and integer ------------------------------------------------------
    def i_shufps(self, ins, fn):
        imm = ins.immediate(2)
        d = self.xreg(ins, 0)
        return (f"{{X128 A={d},B={self.xr(ins, 1)},Rr;Rr.d[0]=A.d[{imm & 3}];Rr.d[1]=A.d[{(imm >> 2) & 3}];"
                f"Rr.d[2]=B.d[{(imm >> 4) & 3}];Rr.d[3]=B.d[{(imm >> 6) & 3}];{d}=Rr;}}")

    def i_shufpd(self, ins, fn):
        imm = ins.immediate(2)
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},B={self.xr(ins, 1)},Rr;Rr.q[0]=A.q[{imm & 1}];Rr.q[1]=B.q[{(imm >> 1) & 1}];{d}=Rr;}}"

    def i_pshufd(self, ins, fn):
        imm = ins.immediate(2)
        d = self.xreg(ins, 0)
        return (f"{{X128 B={self.xr(ins, 1)},Rr;" + "".join(f"Rr.d[{i}]=B.d[{(imm >> (2 * i)) & 3}];" for i in range(4))
                + f"{d}=Rr;}}")

    def i_pshuflw(self, ins, fn):
        imm = ins.immediate(2)
        d = self.xreg(ins, 0)
        return (f"{{X128 B={self.xr(ins, 1)},Rr=B;" + "".join(f"Rr.w[{i}]=B.w[{(imm >> (2 * i)) & 3}];" for i in range(4))
                + f"{d}=Rr;}}")

    def i_pshufhw(self, ins, fn):
        imm = ins.immediate(2)
        d = self.xreg(ins, 0)
        return (f"{{X128 B={self.xr(ins, 1)},Rr=B;" + "".join(f"Rr.w[{4 + i}]=B.w[{4 + ((imm >> (2 * i)) & 3)}];" for i in range(4))
                + f"{d}=Rr;}}")

    def i_pextrw(self, ins, fn):   # to a register (zero-extended) or, SSE4.1, to memory
        w = 32 if ins.op_kind(0) == K.REGISTER else 16
        return self.wr(ins, 0, f"(u32){self.xreg(ins, 1)}.w[{ins.immediate(2) & 7}]", w)

    def i_pinsrw(self, ins, fn):
        return f"{self.xreg(ins, 0)}.w[{ins.immediate(2) & 7}]=(u16){self.rd(ins, 1, 16 if ins.op_kind(1) == K.MEMORY else 32)};"

    def unpck(self, ins, lanes, size, high):
        d = self.xreg(ins, 0)
        n = 16 // size
        idx = {1: "b", 2: "w", 4: "d", 8: "q"}[size]
        off = n // 2 if high else 0
        body = "".join(f"Rr.{idx}[{2 * i}]=A.{idx}[{off + i}];Rr.{idx}[{2 * i + 1}]=B.{idx}[{off + i}];" for i in range(n // 2))
        return f"{{X128 A={d},B={self.xr(ins, 1)},Rr;{body}{d}=Rr;}}"

    def i_unpcklps(self, ins, fn): return self.unpck(ins, 4, 4, False)
    def i_unpckhps(self, ins, fn): return self.unpck(ins, 4, 4, True)
    def i_unpcklpd(self, ins, fn): return self.unpck(ins, 2, 8, False)
    def i_unpckhpd(self, ins, fn): return self.unpck(ins, 2, 8, True)
    def i_punpcklbw(self, ins, fn): return self.unpck(ins, 16, 1, False)
    def i_punpckhbw(self, ins, fn): return self.unpck(ins, 16, 1, True)
    def i_punpcklwd(self, ins, fn): return self.unpck(ins, 8, 2, False)
    def i_punpckhwd(self, ins, fn): return self.unpck(ins, 8, 2, True)
    def i_punpckldq(self, ins, fn): return self.unpck(ins, 4, 4, False)
    def i_punpckhdq(self, ins, fn): return self.unpck(ins, 4, 4, True)
    def i_punpcklqdq(self, ins, fn): return self.unpck(ins, 2, 8, False)
    def i_punpckhqdq(self, ins, fn): return self.unpck(ins, 2, 8, True)

    def lanewise(self, ins, idx, n, expr):
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},B={self.xr(ins, 1)};for(int i=0;i<{n};i++)A.{idx}[i]={expr};{d}=A;}}"

    def i_paddb(self, ins, fn): return self.lanewise(ins, "b", 16, "A.b[i]+B.b[i]")
    def i_paddw(self, ins, fn): return self.lanewise(ins, "w", 8, "A.w[i]+B.w[i]")
    def i_paddd(self, ins, fn): return self.lanewise(ins, "d", 4, "A.d[i]+B.d[i]")
    def i_paddq(self, ins, fn): return self.lanewise(ins, "q", 2, "A.q[i]+B.q[i]")
    def i_psubb(self, ins, fn): return self.lanewise(ins, "b", 16, "A.b[i]-B.b[i]")
    def i_psubw(self, ins, fn): return self.lanewise(ins, "w", 8, "A.w[i]-B.w[i]")
    def i_psubd(self, ins, fn): return self.lanewise(ins, "d", 4, "A.d[i]-B.d[i]")
    def i_psubq(self, ins, fn): return self.lanewise(ins, "q", 2, "A.q[i]-B.q[i]")
    def i_pcmpeqb(self, ins, fn): return self.lanewise(ins, "b", 16, "A.b[i]==B.b[i]?0xff:0")
    def i_pcmpeqw(self, ins, fn): return self.lanewise(ins, "w", 8, "A.w[i]==B.w[i]?0xffff:0")
    def i_pcmpeqd(self, ins, fn): return self.lanewise(ins, "d", 4, "A.d[i]==B.d[i]?~0u:0")
    def i_pcmpgtb(self, ins, fn): return self.lanewise(ins, "b", 16, "A.sb[i]>B.sb[i]?0xff:0")
    def i_pcmpgtd(self, ins, fn): return self.lanewise(ins, "d", 4, "A.sd[i]>B.sd[i]?~0u:0")
    def i_pmulld(self, ins, fn): return self.lanewise(ins, "d", 4, "A.d[i]*B.d[i]")
    def i_pmulhuw(self, ins, fn): return self.lanewise(ins, "w", 8, "(u16)(((u32)A.w[i]*B.w[i])>>16)")
    def i_pcmpeqq(self, ins, fn): return self.lanewise(ins, "q", 2, "A.q[i]==B.q[i]?~0ull:0")

    def pshift(self, ins, idx, n, bits, op, arith=False):
        d = self.xreg(ins, 0)
        if ins.op_kind(1) in IMM_KINDS:
            cnt = f"{ins.immediate(1) & 0xFF}"
        else:
            cnt = f"({self.xr(ins, 1)}).q[0]"
        lane = {"b": "sb", "w": "sw", "d": "sd", "q": "sq"}[idx] if arith else idx
        if arith:
            body = f"A.{lane}[i]=A.{lane}[i]>>(n>{bits - 1}?{bits - 1}:n);"
        else:
            body = f"A.{idx}[i]=n>{bits - 1}?0:(A.{idx}[i]{op}n);"
        return f"{{X128 A={d};u64 n={cnt};for(int i=0;i<{n};i++){body}{d}=A;}}"

    def i_psllw(self, ins, fn): return self.pshift(ins, "w", 8, 16, "<<")
    def i_pslld(self, ins, fn): return self.pshift(ins, "d", 4, 32, "<<")
    def i_psllq(self, ins, fn): return self.pshift(ins, "q", 2, 64, "<<")
    def i_psrlw(self, ins, fn): return self.pshift(ins, "w", 8, 16, ">>")
    def i_psrld(self, ins, fn): return self.pshift(ins, "d", 4, 32, ">>")
    def i_psrlq(self, ins, fn): return self.pshift(ins, "q", 2, 64, ">>")
    def i_psraw(self, ins, fn): return self.pshift(ins, "w", 8, 16, ">>", True)
    def i_psrad(self, ins, fn): return self.pshift(ins, "d", 4, 32, ">>", True)

    def i_pslldq(self, ins, fn):
        n = ins.immediate(1) & 0xFF
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},Rr={{0}};for(int i=0;i<16;i++)Rr.b[i]=(i>={n}&&{n}<16)?A.b[i-{n}]:0;{d}=Rr;}}"

    def i_psrldq(self, ins, fn):
        n = ins.immediate(1) & 0xFF
        d = self.xreg(ins, 0)
        return f"{{X128 A={d},Rr={{0}};for(int i=0;i<16;i++)Rr.b[i]=(i+{n}<16)?A.b[i+{n}]:0;{d}=Rr;}}"

    def i_pmovmskb(self, ins, fn):
        s = self.xreg(ins, 1)
        return self.wr(ins, 0, f"({{u32 m=0;for(int i=0;i<16;i++)m|=(u32)({s}.b[i]>>7)<<i;m;}})")

    def i_movmskps(self, ins, fn):
        s = self.xreg(ins, 1)
        return self.wr(ins, 0, f"({{u32 m=0;for(int i=0;i<4;i++)m|=({s}.d[i]>>31)<<i;m;}})")

    def i_movmskpd(self, ins, fn):
        s = self.xreg(ins, 1)
        return self.wr(ins, 0, f"((u32)({s}.q[0]>>63)|((u32)({s}.q[1]>>63)<<1))")

    def i_insertps(self, ins, fn):
        imm = ins.immediate(2)
        d = self.xreg(ins, 0)
        src = "R32(ea)" if ins.op_kind(1) == K.MEMORY else f"{self.xreg(ins, 1)}.d[{(imm >> 6) & 3}]"
        zm = imm & 15
        return (f"{{X128 A={d};A.d[{(imm >> 4) & 3}]={src};" + "".join(f"A.d[{i}]=0;" for i in range(4) if zm >> i & 1)
                + f"{d}=A;}}")

    def blendv(self, ins, idx, n, bits):
        d = self.xreg(ins, 0)
        mask = self.xreg(ins, 2) if ins.op_count > 2 else "x0"   # legacy form uses xmm0 implicitly
        sidx = {"b": "sb", "d": "sd", "q": "sq"}[idx]
        return f"{{X128 A={d},B={self.xr(ins, 1)},Mk={mask};for(int i=0;i<{n};i++)if(Mk.{sidx}[i]<0)A.{idx}[i]=B.{idx}[i];{d}=A;}}"

    def i_blendvps(self, ins, fn): return self.blendv(ins, "d", 4, 32)
    def i_blendvpd(self, ins, fn): return self.blendv(ins, "q", 2, 64)
    def i_pblendvb(self, ins, fn): return self.blendv(ins, "b", 16, 8)

    def blendi(self, ins, idx, n):
        d = self.xreg(ins, 0)
        imm = ins.immediate(2)
        return f"{{X128 A={d},B={self.xr(ins, 1)};" + "".join(f"A.{idx}[{i}]=B.{idx}[{i}];" for i in range(n) if imm >> i & 1) + f"{d}=A;}}"

    def i_blendps(self, ins, fn): return self.blendi(ins, "d", 4)
    def i_blendpd(self, ins, fn): return self.blendi(ins, "q", 2)
    def i_pblendw(self, ins, fn): return self.blendi(ins, "w", 8)

    def i_ptest(self, ins, fn):
        d = self.xreg(ins, 0)
        return (f"{{X128 A={d},B={self.xr(ins, 1)};ZF=((A.q[0]&B.q[0])|(A.q[1]&B.q[1]))==0;"
                f"CF=((~A.q[0]&B.q[0])|(~A.q[1]&B.q[1]))==0;OF=0;SF=0;PF=0;}}")

    def i_pminsd(self, ins, fn): return self.lanewise(ins, "d", 4, "A.sd[i]<B.sd[i]?A.d[i]:B.d[i]")
    def i_pmaxsd(self, ins, fn): return self.lanewise(ins, "d", 4, "A.sd[i]>B.sd[i]?A.d[i]:B.d[i]")
    def i_pminud(self, ins, fn): return self.lanewise(ins, "d", 4, "A.d[i]<B.d[i]?A.d[i]:B.d[i]")
    def i_pmaxud(self, ins, fn): return self.lanewise(ins, "d", 4, "A.d[i]>B.d[i]?A.d[i]:B.d[i]")

    def i_pextrd(self, ins, fn):
        return self.wr(ins, 0, f"{self.xreg(ins, 1)}.d[{ins.immediate(2) & 3}]", 32)

    def i_pinsrd(self, ins, fn):
        return f"{self.xreg(ins, 0)}.d[{ins.immediate(2) & 3}]={self.rd(ins, 1, 32)};"

    def i_pextrq(self, ins, fn):
        return self.wr(ins, 0, f"{self.xreg(ins, 1)}.q[{ins.immediate(2) & 1}]", 64)

    def i_pinsrq(self, ins, fn):
        return f"{self.xreg(ins, 0)}.q[{ins.immediate(2) & 1}]={self.rd(ins, 1, 64)};"


# Mnemonic enum value -> lowercase name, and the classes of names handled specially.
MNEMONIC_NAME = {getattr(M, n): n.lower() for n in dir(M) if n.isupper() and not n.startswith("_")}
for cc in ("O", "NO", "B", "AE", "E", "NE", "BE", "A", "S", "NS", "P", "NP", "L", "GE", "LE", "G"):
    MNEMONIC_NAME[getattr(M, "J" + cc)] = "jcc"
    MNEMONIC_NAME[getattr(M, "SET" + cc)] = "setcc"
    MNEMONIC_NAME[getattr(M, "CMOV" + cc)] = "cmovcc"
LOCK_OK = {"add", "sub", "and", "or", "xor", "inc", "dec", "cmpxchg", "cmpxchg16b", "xadd", "xchg"}
NO_EA = {"lea_never"}


# ======================================================================= function
class Func:
    def __init__(self, prog: Program, em: Emitter, entry: int):
        self.prog, self.em, self.entry = prog, em, entry
        self.instrs, _, _ = prog.walk(entry)
        self.end = prog.bound_of(entry)
        self.labels: set[int] = set()
        self.eh = prog.eh.get(entry)

    def fname(self, va: int) -> str:
        return f"F_{va:x}"

    def goto(self, t: int) -> str:
        if self.prog.is_local(self.entry, self.end, t) and t in self.instrs:
            self.labels.add(t)
            return f"goto L_{t:x};"
        if t in self.prog.seeds:
            return f"{self.pass_flags(self.prog.flags_in(t))}SPILL();return {self.fname(t)}(c);"
        if not self.prog.img.is_code(t):
            return f"rc_trap(c,{t:#x}ull,\"jump outside code\");"
        return f"{self.pass_flags(31)}SPILL();return rc_jump(c,IMG({t - self.prog.img.base:#x}));"

    @staticmethod
    def pass_flags(mask: int) -> str:
        """Store the flags a jump target reads on entry (see Program.flags_in)."""
        return "".join(f"c->fl[{i}]={n};" for i, n in enumerate(Program.FLAG_ORDER) if mask >> i & 1)

    def direct(self, t: int) -> str | None:
        """Function name for a direct call target, or None to dispatch at runtime."""
        return self.fname(t) if t in self.prog.seeds else None

    REG_RE = re.compile(r"\b(rax|rcx|rdx|rbx|rsp|rbp|rsi|rdi|r8|r9|r10|r11|r12|r13|r14|r15)\b")
    XMM_RE = re.compile(r"\bx(1[0-5]|[0-9])\b")

    def regs_used(self, text: str):
        gp = {GPR_NAMES.index(m) for m in self.REG_RE.findall(text)}
        gp.add(4)  # rsp: always needed for calls/returns
        xm = {int(m) for m in self.XMM_RE.findall(text)}
        return sorted(gp), sorted(xm)

    ARG_REGS = (1, 2, 8, 9)   # rcx rdx r8 r9
    CT = {"void": "void", "ptr": "void*", "fn": "void*", "f32": "float", "f64": "double", "u8": "u8", "s8": "s8",
          "u16": "u16", "s16": "s16", "u32": "u32", "s32": "s32", "u64": "u64", "s64": "s64"}

    def render_bridge(self, e: dict) -> str:
        """Thunk: Windows x64 call -> native AAPCS64 call (clang lowers the
        typed call). Arguments by position: rcx/rdx/r8/r9 or xmm0-3, then the
        stack above the return address and the 32-byte home area."""
        f = self.fname(self.entry)
        if e["kind"] == "trap":
            msg = f"runtime function {e['name'][:120]} has no ABI bridge ({e['reason']})".replace("\\", "/").replace('"', "'")
            return f'int {f}(Ctx *c) {{ rc_trap(c,{self.entry:#x}ull,"{msg}"); }}'
        ct = self.CT
        n = "N_" + re.sub(r"[^A-Za-z0-9_]", "_", e["symbol"])
        # one neutral declaration per symbol, called through a typed pointer: the
        # same native function can be bound at several addresses with signatures
        # that differ in signedness
        decl = f'extern void {n}(void) __asm__("{e["symbol"]}");'
        fty = f'{ct[e["ret"]]}(*)({", ".join(ct[t] for t in e["params"]) or "void"})'
        args = []
        for i, t in enumerate(e["params"]):
            if t in ("f32", "f64"):
                lane = "f[0]" if t == "f32" else "g[0]"
                args.append(f"c->x[{i}].{lane}" if i < 4 else f"rc_{t}_at(sp+{8 + 8 * i:#x})")
            else:
                v = f"c->r[{self.ARG_REGS[i]}]" if i < 4 else f"R64(sp+{8 + 8 * i:#x})"
                if t == "fn":   # guest function pointer -> host-callable trampoline
                    args.append(f"(void*)(uintptr_t)rc_tramp_for({v})")
                else:
                    args.append(f"(void*)(uintptr_t){v}" if t == "ptr" else f"({ct[t]}){v}")
        call = f"(({fty}){n})({','.join(args)})"
        r = e["ret"]
        if r == "void":
            body = f"{call};"
        elif r in ("f32", "f64"):
            body = f"{ct[r]} v={call};c->x[0]=(X128){{{{0}}}};c->x[0].{'f' if r == 'f32' else 'g'}[0]=v;"
        elif r == "ptr":
            body = f"c->r[0]=(u64)(uintptr_t){call};"
        else:
            body = f"c->r[0]=(u64){call};"
        return f"{decl}\nint {f}(Ctx *c) {{ u64 sp=c->r[4]; {body} c->r[4]=sp+8; return 0; }}"

    def render(self) -> tuple[str, list[str]]:
        br = self.prog.bridge.get(self.entry)
        if br:
            return self.render_bridge(br), []
        host = self.prog.host_impl.get(self.entry)
        if host:   # replaced by host code, which reads its arguments from c
            return f"int {self.fname(self.entry)}(Ctx *c) {{ {host}(c); return 0; }}", []
        body, problems = [], []
        order = sorted(self.instrs)
        for idx, va in enumerate(order):
            ins = self.instrs[va]
            try:
                if ins.code == I.Code.INVALID:
                    raise Unsupported("invalid encoding")
                line = self.em.emit(ins, self)
            except Unsupported as e:
                name = str(e)
                problems.append(name)
                self.em.unsupported[name] += 1
                line = f"rc_unsupported(c,{va:#x}ull,\"{name}\");"
            body.append((va, line))
            fc = ins.flow_control
            ends = fc in (FC.UNCONDITIONAL_BRANCH, FC.INDIRECT_BRANCH, FC.RETURN, FC.EXCEPTION) or \
                (fc == FC.INTERRUPT and ins.mnemonic == M.INT3) or ins.code == I.Code.INVALID
            if not ends:
                nxt = ins.next_ip
                following = order[idx + 1] if idx + 1 < len(order) else None
                if following != nxt:
                    body.append((None, self.goto(nxt)))
        if order and order[0] != self.entry:
            # code below the entry (a jump target at a lower address, such as
            # a shared tail): the body is in address order, so start at the entry
            self.labels.add(self.entry)
            body.insert(0, (None, f"goto L_{self.entry:x};"))
            self.prog.entry_not_first = getattr(self.prog, "entry_not_first", 0) + 1
        gp, xm = self.regs_used("\n".join(line for _, line in body))
        out = [f"int {self.fname(self.entry)}(Ctx *c) {{"]
        if gp:
            out.append("  u64 " + ",".join(f"{GPR_NAMES[i]}=c->r[{i}]" for i in gp) + ";")
        if xm:
            out.append("  X128 " + ",".join(f"x{i}=c->x[{i}]" for i in xm) + ";")
        out.append("  u8 CF=0,ZF=0,SF=0,OF=0,PF=0;(void)CF;(void)ZF;(void)SF;(void)OF;(void)PF;")
        fin = self.prog.flags_in(self.entry)
        if fin:   # entered by a jump that left flags live (Program.flags_in)
            out.append("  " + "".join(f"{n}=c->fl[{i}];" for i, n in enumerate(Program.FLAG_ORDER) if fin >> i & 1))
        spill = "".join(f"c->r[{i}]={GPR_NAMES[i]};" for i in gp) + "".join(f"c->x[{i}]=x{i};" for i in xm)
        reload = "".join(f"{GPR_NAMES[i]}=c->r[{i}];" for i in gp) + "".join(f"x{i}=c->x[{i}];" for i in xm)
        out.append(f"#define SPILL() do{{{spill}}}while(0)")
        out.append(f"#define RELOAD() do{{{reload}}}while(0)")
        if self.eh:
            conts = sorted(c for c in self.prog.conts.get(self.entry, ()) if c in self.instrs)
            self.labels |= set(conts)
            body = [(va, line.replace("SPILL();return ", "est=-1;SPILL();return ")) for va, line in body]
            cases = "".join(f"case {c - self.prog.img.base:#x}:goto L_{c:x};" for c in conts)
            out.append("  int est=-1;u64 eh_resume=0;")
            out.append("  for(;;){try{")
            out.append(f"  if(eh_resume){{u64 r_=eh_resume-IMG(0);eh_resume=0;switch(r_){{{cases}"
                       f"default:rc_trap(c,{self.entry:#x}ull,\"unknown EH continuation\");}}}}")
        for va, line in body:
            if va is not None and va in self.labels:
                out.append(f"L_{va:x}:;")
            out.append("  " + line)
        if self.eh:
            out.append("  }catch(...){")
            out.append("  rsp+=8;   // the return address pushed for the call that threw")
            out.append(f"  eh_resume=rc_eh_dispatch(c,&EH_{self.entry:x},est,{self.frame_expr()});est=-1;")
            out.append("  }}")
        out.append("#undef SPILL")
        out.append("#undef RELOAD")
        out.append("}")
        src = "\n".join(out)
        if self.eh:
            src = self.eh_tables() + src
        return src, problems

    def frame_expr(self) -> str:
        """Establisher frame at a call site: frame register - 16*offset when the
        unwind info sets one, else rsp after the prologue (= rsp at the call)."""
        img = self.prog.img
        o = img.pe.off(self.prog.unwind_rva[self.entry])
        b = img.pe.data[o + 3]
        reg, off = b & 15, b >> 4
        own = f"({GPR_NAMES[reg]}-{off * 16:#x})" if reg else "rsp"
        if self.eh.is_catch:   # a catch funclet: the parent frame is saved in its own frame
            return f"R64({own}+{self.eh.disp_frame:#x})"
        return own

    def eh_tables(self) -> str:
        eh, x = self.eh, f"{self.entry:x}"
        fn = lambda va: self.fname(va) if va is not None and va in self.prog.seeds else "0"
        lit = lambda n: '"' + n.replace("\\", "\\\\").replace('"', '\\"').replace("?", "\\?") + '"' if n else "0"
        out = []
        for i, tr in enumerate(eh.tries):
            img_base = self.prog.img.base
            conts = lambda h: (f"{len(h.continuations)},{{" +
                               ",".join(f"{c - img_base:#x}" for c in h.continuations) + "}")
            hs = ",".join(f"{{{h.adjectives:#x},{lit(h.type_name)},{h.catch_obj},{fn(h.funclet)},{conts(h)}}}"
                          for h in tr.handlers)
            out.append(f"static const RcEHHandler EHH_{x}_{i}[]={{{hs}}};")
        if eh.tries:
            ts = ",".join(f"{{{t.low},{t.high},{t.catch_high},{len(t.handlers)},EHH_{x}_{i}}}" for i, t in enumerate(eh.tries))
            out.append(f"static const RcEHTry EHT_{x}[]={{{ts}}};")
        if eh.unwind:
            us = ",".join(f"{{{n},{fn(a)}}}" for n, a in eh.unwind)
            out.append(f"static const RcEHUnwind EHU_{x}[]={{{us}}};")
        out.append(f"static const RcEHInfo EH_{x}={{{len(eh.unwind)},{f'EHU_{x}' if eh.unwind else '0'},"
                   f"{len(eh.tries)},{f'EHT_{x}' if eh.tries else '0'},{eh.base},{eh.base_catch_high}}};")
        return "\n".join(out) + "\n"


# =========================================================================== main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--section", action="append")
    ap.add_argument("--seeds", type=Path)
    ap.add_argument("--per-file", type=int, default=1500)
    ap.add_argument("--stats-only", action="store_true")
    ap.add_argument("--bridge", type=Path)
    a = ap.parse_args()

    out = a.out.resolve()
    if out == REPO or REPO in out.parents:
        sys.exit("error: --out must be outside the repository (it holds code derived from the game)")
    t0 = time.time()
    img = Image(a.image)
    extra = [int(l, 16) for l in a.seeds.read_text().split()] if a.seeds else []
    bridge, codegen_reg = None, 0
    if a.bridge:
        doc = json.loads(a.bridge.read_text())
        bridge = doc.get("functions", doc)
        codegen_reg = int(doc.get("codegen_registration", "0"), 16)
        if codegen_reg:
            extra.append(codegen_reg)   # only data points at it (the runtime calls it)
        # functions the code registration's tables point at, in any section
        extra.extend(int(v, 16) for v in doc.get("seeds", []))
    prog = Program(img, a.section, extra, bridge)
    print(f"  seeds: {len(prog.seeds):,} (pdata {len(prog.bounds):,}, relocs {len(img.relocs):,})", flush=True)
    if prog.bridge:
        kinds = collections.Counter(e["kind"] for e in prog.bridge.values())
        print(f"  bridge: {kinds['bridge']} thunks into native code, {kinds['trap']} traps", flush=True)
    entries = prog.discover()
    print(f"  functions after discovery: {len(entries):,} ({time.time() - t0:.0f}s); C++ EH: {prog.eh_stats}", flush=True)

    em = Emitter(img)
    out.mkdir(parents=True, exist_ok=True)
    stats = {"functions": len(entries), "clean": 0, "with_unsupported": 0, "instructions": 0}
    file_idx, buf, n_in_file = 0, [], 0
    eh_idx, eh_buf = 0, []
    for old in list(out.glob("fns_*.c")) + list(out.glob("eh_*.cpp")):
        old.unlink()

    def flush():
        nonlocal file_idx, buf, n_in_file
        if buf and not a.stats_only:
            (out / f"fns_{file_idx:04d}.c").write_text('#include "recomp.h"\n#include "rc_eh.h"\n#include "decls.h"\n\n'
                                                       + "\n\n".join(buf) + "\n")
        file_idx += 1
        buf, n_in_file = [], 0

    def flush_eh():
        # functions with C++ EH tables are C++ (try/catch around the body)
        nonlocal eh_idx, eh_buf
        if eh_buf and not a.stats_only:
            (out / f"eh_{eh_idx:04d}.cpp").write_text('#include "recomp.h"\n#include "rc_eh.h"\n#include "decls.h"\n\n'
                                                     + "\n\n".join(eh_buf) + "\n")
        eh_idx += 1
        eh_buf = []

    per_sec = collections.defaultdict(lambda: {"functions": 0, "clean": 0, "instructions": 0, "unsupported": collections.Counter()})
    for k, va in enumerate(entries):
        f = Func(prog, em, va)
        src, problems = f.render()
        ps = per_sec[img.sec_of(va)["name"]]
        ps["functions"] += 1
        ps["clean"] += not problems
        ps["instructions"] += len(f.instrs)
        ps["unsupported"].update(problems)
        stats["instructions"] += len(f.instrs)
        stats["clean" if not problems else "with_unsupported"] += 1
        if f.eh:
            eh_buf.append(src)
            if len(eh_buf) >= a.per_file // 2:
                flush_eh()
            continue
        buf.append(src)
        n_in_file += 1
        if n_in_file >= a.per_file:
            flush()
        if k % 20000 == 0 and k:
            print(f"  translated {k:,}/{len(entries):,} ({time.time() - t0:.0f}s)", flush=True)
    flush()
    flush_eh()
    stats["eh"] = prog.eh_stats

    if not a.stats_only:
        decls = ["#pragma once", '#include "recomp.h"', "#ifdef __cplusplus", 'extern "C" {', "#endif"] + \
            [f"int F_{va:x}(Ctx *c);" for va in entries] + ["#ifdef __cplusplus", "}", "#endif"]
        (out / "decls.h").write_text("\n".join(decls) + "\n")
        tab = ['#include "decls.h"', f"const u64 rc_pref_base = {img.base:#x}ull;",
               f"const u32 rc_fn_count = {len(entries)};",
               "const u32 rc_fn_rva[] = {" + ",".join(f"{va - img.base:#x}" for va in entries) + "};",
               "GFn const rc_fn_ptr[] = {" + ",".join(f"F_{va:x}" for va in entries) + "};"]
        exps = prog.exports()
        tab.append(f"const u32 rc_export_count = {len(exps)};")
        # RVA of the generated s_Il2CppCodegenRegistration(), 0 if none (rc_il2cpp.cpp)
        tab.append(f"const u32 rc_codegen_registration_rva = {codegen_reg - img.base if codegen_reg else 0:#x};")
        tab.append("const char *const rc_export_name[] = {" + ",".join(f'"{n}"' for n, _ in exps) + "};")
        tab.append("const u32 rc_export_rva[] = {" + ",".join(f"{r:#x}" for _, r in exps) + "};")
        (out / "table.c").write_text("\n".join(tab) + "\n")

    stats["unsupported_top"] = em.unsupported.most_common(60)
    stats["sections"] = {n: {**{k: v for k, v in d.items() if k != "unsupported"},
                             "unsupported_top": d["unsupported"].most_common(20)} for n, d in per_sec.items()}
    stats["seconds"] = round(time.time() - t0, 1)
    stats["flags_live_in"] = sum(1 for v in getattr(prog, "_flags_in", {}).values() if v)
    stats["entry_not_lowest"] = getattr(prog, "entry_not_first", 0)
    stats["unrecovered_jump_tables"] = [hex(v) for v in sorted(em.unrecovered_tables)]
    (out / "stats.json").write_text(json.dumps(stats, indent=1))
    pct = 100.0 * stats["clean"] / max(1, stats["functions"])
    print(f"  done: {stats['functions']:,} functions, {stats['instructions']:,} instructions, "
          f"{pct:.1f}% fully translated, {stats['seconds']}s; "
          f"{stats['flags_live_in']:,} take flags from the code that jumps to them, "
          f"{stats['entry_not_lowest']:,} continue below their entry")
    if em.unrecovered_tables:
        print(f"  jump tables not recovered: {len(em.unrecovered_tables)} "
              f"({', '.join(stats['unrecovered_jump_tables'][:8])}); see stats.json")
    for n, d in stats["sections"].items():
        print(f"  [{n}] {d['functions']:,} functions, {d['instructions']:,} instructions, "
              f"{100.0 * d['clean'] / max(1, d['functions']):.2f}% clean; unsupported: "
              + (", ".join(f"{m}: {c}" for m, c in d["unsupported_top"][:12]) or "none"))
    if em.unsupported:
        print("  unsupported (instruction: count): " + ", ".join(f"{n}: {c}" for n, c in em.unsupported.most_common(25)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
