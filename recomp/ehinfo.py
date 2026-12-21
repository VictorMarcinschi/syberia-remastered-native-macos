"""MSVC C++ exception tables (x64), read into one model for the translator.

Two encodings exist:
  FH3  __CxxFrameHandler3: FuncInfo with magic 0x1993052x, fixed-size records
       (what clang-cl emits; used by our tests)
  FH4  __CxxFrameHandler4: compressed tables (MSVC 2019+; what the game uses)

Model, per function that has C++ EH data (addresses are VAs):
  states     ip -> state: sorted [(start_va, state)], state -1 = no object/try
  unwind     unwind[state] = (next_state, cleanup_funclet_va or None)
  tries      [Try(low, high, catch_high, handlers)], innermost first
  Handler    adjectives, type_name (None = catch(...)), catch_obj (frame
             offset of the catch object or 0), funclet va, continuations
  is_catch   this function is a catch funclet (its tables describe a try
             nested inside a catch block); disp_frame locates the parent frame
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

UNW_FLAG_EHANDLER, UNW_FLAG_UHANDLER, UNW_FLAG_CHAININFO = 1, 2, 4

# HandlerType adjectives
HT_IsConst, HT_IsVolatile, HT_IsUnaligned, HT_IsReference = 1, 2, 4, 8
HT_IsResumable, HT_IsStdDotDot, HT_IsComplusEh = 0x10, 0x40, 0x80000000


@dataclass
class Handler:
    adjectives: int
    type_va: int            # TypeDescriptor, 0 for catch(...)
    type_name: str | None
    catch_obj: int          # offset of the catch object from the establisher frame, 0 = none
    funclet: int
    continuations: list[int] = field(default_factory=list)
    frame: int = 0          # FH3: where the funclet keeps the parent's establisher frame


@dataclass
class Try:
    low: int
    high: int
    catch_high: int
    handlers: list[Handler]


@dataclass
class FuncEH:
    func: int
    kind: str                                  # "fh3" or "fh4"
    states: list[tuple[int, int]]
    unwind: list[tuple[int, int | None]]
    tries: list[Try]
    is_catch: bool = False
    disp_frame: int = 0
    noexcept: bool = False
    # a funclet sharing its parent's tables (FH3): only tries nested in its
    # catch block apply, and unwinding stops at the enclosing try's high state
    base: int = -1
    base_catch_high: int = 1 << 30

    def state_at(self, va: int) -> int:
        st = -1
        for start, s in self.states:
            if start <= va:
                st = s
            else:
                break
        return st


class Reader:
    """FH4 compressed integers (see MSVC's ehdata4.h for the scheme): the low
    bits of the first byte give the length, 1-4 bytes little-endian with the
    length bits shifted out, or 0xF followed by 4 raw bytes."""

    def __init__(self, data: bytes, pos: int):
        self.d, self.p = data, pos

    def u(self) -> int:
        b = self.d[self.p]
        if b & 1 == 0:
            n = 1
        elif b & 3 == 1:
            n = 2
        elif b & 7 == 3:
            n = 3
        elif b & 15 == 7:
            n = 4
        else:
            v = struct.unpack_from("<I", self.d, self.p + 1)[0]
            self.p += 5
            return v
        v = int.from_bytes(self.d[self.p:self.p + n], "little") >> n
        self.p += n
        return v

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.d, self.p)[0]
        self.p += 4
        return v

    def byte(self) -> int:
        v = self.d[self.p]
        self.p += 1
        return v


class EHTables:
    def __init__(self, pe, image_base: int):
        self.pe, self.base = pe, image_base
        self.d = pe.data
        self.handler_names: dict[int, str] = {}

    # -- helpers
    def off(self, rva: int) -> int:
        return self.pe.off(rva)

    def type_name(self, rva: int) -> str | None:
        if not rva:
            return None
        o = self.off(rva) + 16                  # TypeDescriptor: pVFTable, spare, name[]
        end = self.d.index(b"\0", o)
        return self.d[o:end].decode("latin-1")

    def unwind_handler(self, unwind_rva: int):
        """(handler_rva, handler_data_offset) of an UNWIND_INFO, or None."""
        o = self.off(unwind_rva)
        flags, ncodes = self.d[o] >> 3, self.d[o + 2]
        if flags & UNW_FLAG_CHAININFO or not flags & (UNW_FLAG_EHANDLER | UNW_FLAG_UHANDLER):
            return None
        ho = o + 4 + ((ncodes + 1) & ~1) * 2
        return struct.unpack_from("<I", self.d, ho)[0], ho + 4

    # -- FH4
    def fh4(self, func_rva: int, info_rva: int) -> FuncEH:
        r = Reader(self.d, self.off(info_rva))
        h = r.byte()
        is_catch, separated, bbt = h & 1, h & 2, h & 4
        has_uw, has_try, noexcept = h & 8, h & 16, h & 64
        if bbt:
            r.u()
        uw_rva = r.i32() if has_uw else 0
        try_rva = r.i32() if has_try else 0
        ip_rva = r.i32()
        disp_frame = r.u() if is_catch else 0
        fbase = self.base + func_rva

        # ip -> state (separated code: one map per segment)
        states: list[tuple[int, int]] = []
        maps = []
        if separated:
            s = Reader(self.d, self.off(ip_rva))
            for _ in range(s.u()):
                seg, disp = s.i32(), s.i32()
                maps.append((seg, disp))
        else:
            maps.append((func_rva, ip_rva))
        for seg, disp in maps:
            s = Reader(self.d, self.off(disp))
            ip = self.base + seg
            for _ in range(s.u()):
                ip += s.u()
                states.append((ip, s.u() - 1))
        states.sort()

        # unwind map: entries in state order; each names the entry to continue
        # with as a byte distance back from its own start (past the first = -1)
        unwind: list[tuple[int, int | None]] = []
        if uw_rva:
            s = Reader(self.d, self.off(uw_rva))
            n = s.u()
            starts, raw = [], []
            for _ in range(n):
                starts.append(s.p)
                v = s.u()
                back, typ = v >> 2, v & 3
                action = None
                if typ in (1, 2):
                    action = self.base + s.i32()
                    s.u()                                   # object offset
                elif typ == 3:
                    action = self.base + s.i32()
                raw.append((back, action))
            index = {p: i for i, p in enumerate(starts)}
            for i, (back, action) in enumerate(raw):
                tgt = starts[i] - back
                nxt = index.get(tgt, -1) if back else -1
                if back and tgt not in index and tgt >= starts[0]:
                    raise ValueError(f"unwind entry {i}: back link into the middle of an entry")
                unwind.append((nxt, action))

        tries: list[Try] = []
        if try_rva:
            s = Reader(self.d, self.off(try_rva))
            for _ in range(s.u()):
                low, high, chigh = s.u(), s.u(), s.u()
                harr = s.i32()
                hs = Reader(self.d, self.off(harr))
                handlers = []
                for _ in range(hs.u()):
                    hh = hs.byte()
                    adj = hs.u() if hh & 1 else 0
                    trva = hs.i32() if hh & 2 else 0
                    cobj = hs.u() if hh & 4 else 0
                    funclet = self.base + hs.i32()
                    conts = []
                    for _ in range((hh >> 4) & 3):
                        conts.append(self.base + hs.i32() if hh & 8 else fbase + hs.u())
                    handlers.append(Handler(adj, self.base + trva if trva else 0,
                                            self.type_name(trva), cobj, funclet, conts))
                tries.append(Try(low, high, chigh, handlers))
        return FuncEH(fbase, "fh4", states, unwind, tries, bool(is_catch), disp_frame, bool(noexcept))

    # -- FH3
    def fh3(self, func_rva: int, info_rva: int) -> FuncEH:
        o = self.off(info_rva)
        magic, max_state, uw, ntry, tmap, nip, ipmap = struct.unpack_from("<IiIIIII", self.d, o)
        if magic >> 4 != 0x1993052:
            raise ValueError("not an FH3 FuncInfo")
        unwind = []
        for i in range(max_state):
            to, act = struct.unpack_from("<iI", self.d, self.off(uw) + 8 * i)
            unwind.append((to, self.base + act if act else None))
        tries = []
        for i in range(ntry):
            low, high, chigh, nc, harr = struct.unpack_from("<iiiiI", self.d, self.off(tmap) + 20 * i)
            hs = []
            for k in range(nc):
                adj, trva, cobj, fun, frame = struct.unpack_from("<IIiIi", self.d, self.off(harr) + 20 * k)
                hs.append(Handler(adj, self.base + trva if trva else 0, self.type_name(trva), cobj,
                                  self.base + fun, [], frame))
            tries.append(Try(low, high, chigh, hs))
        states = []
        for i in range(nip):
            ip, st = struct.unpack_from("<Ii", self.d, self.off(ipmap) + 8 * i)
            states.append((self.base + ip, st))
        states.sort()
        return FuncEH(self.base + func_rva, "fh3", states, unwind, tries)

    def read(self, func_rva: int, unwind_rva: int) -> FuncEH | None:
        hu = self.unwind_handler(unwind_rva)
        if hu is None:
            return None
        handler, ho = hu
        name = self.handler_names.get(handler)
        info_rva = struct.unpack_from("<I", self.d, ho)[0]
        if name == "fh3":
            return self.fh3(func_rva, info_rva)
        if name == "fh4":
            return self.fh4(func_rva, info_rva)
        return None

    def all(self) -> dict[int, FuncEH]:
        """Every function whose language handler is a known C++ frame handler."""
        out = {}
        for begin, _end, unwind in self.pe.pdata_entries():
            fe = self.read(begin, unwind)
            if fe is not None:
                out[fe.func] = fe
        return out


def identify_handlers(pe, image_base: int) -> dict[int, str]:
    """Which language-handler RVAs are __CxxFrameHandler3/4, decided by their
    data: every sampled function's handler data must parse as FH3 (magic) or
    FH4 with all funclets inside code."""
    import collections
    t = EHTables(pe, image_base)
    samples = collections.defaultdict(list)
    for begin, _e, unwind in pe.pdata_entries():
        hu = t.unwind_handler(unwind)
        if hu and len(samples[hu[0]]) < 50:
            samples[hu[0]].append((begin, struct.unpack_from("<I", pe.data, hu[1])[0]))

    def in_code(va):
        return any(x["exec"] and x["va"] <= va - image_base < x["va"] + x["vsize"] for x in pe.sections)

    out = {}
    for h, smp in samples.items():
        ok3 = ok4 = 0
        for begin, info in smp:
            try:
                if struct.unpack_from("<I", pe.data, pe.off(info))[0] >> 4 == 0x1993052:
                    t.fh3(begin, info)
                    ok3 += 1
                    continue
                fe = t.fh4(begin, info)
                funs = [x.funclet for tr in fe.tries for x in tr.handlers] + \
                       [a for _, a in fe.unwind if a is not None]
                ok4 += all(in_code(v) for v in funs) and all(in_code(ip) for ip, _ in fe.states)
            except (ValueError, IndexError, struct.error, KeyError):
                pass
        if ok3 == len(smp):
            out[h] = "fh3"
        elif ok4 == len(smp):
            out[h] = "fh4"
    return out


def find_cxx_throw(pe, image_base: int) -> set[int]:
    """VAs of statically linked _CxxThrowException copies: functions that load
    the EH magic 0x19930520 and call RaiseException through the IAT (the game
    links the CRT statically, so there is no import to bind)."""
    import bisect
    import iced_x86 as I
    raise_slots = {image_base + s for s, n in pe.iat_slots().items() if n.split("!")[1] == "RaiseException"}
    if not raise_slots:
        return set()
    funcs = sorted((b, e) for b, e, _ in pe.pdata_entries())
    starts = [b for b, _ in funcs]
    found = set()
    for s in pe.sections:
        if not s["exec"]:
            continue
        raw = pe.data[s["raw"]:s["raw"] + min(s["rsize"], s["vsize"])]
        pos = raw.find(b"\x20\x05\x93\x19")
        while pos >= 0:
            rva = s["va"] + pos
            i = bisect.bisect_right(starts, rva) - 1
            if i >= 0 and funcs[i][0] <= rva < funcs[i][1] and funcs[i][1] - funcs[i][0] < 0x400:
                b, e = funcs[i]
                code = pe.data[pe.off(b):pe.off(b) + (e - b)]
                dec = I.Decoder(64, code, ip=image_base + b)
                magic = calls_raise = False
                for ins in dec:
                    if ins.mnemonic == I.Mnemonic.MOV and ins.op_count == 2 and \
                            ins.op1_kind in (I.OpKind.IMMEDIATE32, I.OpKind.IMMEDIATE32TO64) and \
                            ins.immediate(1) & 0xFFFFFFFF == 0x19930520:
                        magic = True
                    if ins.mnemonic == I.Mnemonic.CALL and ins.is_ip_rel_memory_operand and \
                            ins.ip_rel_memory_address in raise_slots:
                        calls_raise = True
                if magic and calls_raise:
                    found.add(image_base + b)
            pos = raw.find(b"\x20\x05\x93\x19", pos + 1)
    return found
