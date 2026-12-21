"""Call-graph matching of the IL2CPP runtime itself: the Windows .text code of
the game's GameAssembly.dll against the symbolized native arm64 build.

Used by bind_runtime.py after the game-code votes. Steps:
  1. anchors: exported names; string literals referenced by exactly one
     function on each side; the pairs voted by game code
  2. propagation: inside every matched pair, line up the callees (by address
     order) and pair the unmatched ones that sit alone between two matched
     neighbours, or whose string literals single them out
  3. validation: a pair whose own matched callees mostly disagree is dropped
"""
from __future__ import annotations

import collections
import re
import struct
import subprocess
from pathlib import Path

import iced_x86 as I
from iced_x86 import FlowControl as FC
from iced_x86 import Mnemonic as M
from iced_x86 import OpKind as K
from iced_x86 import Register as R

# Native names that are never a binding target: the Itanium C++ EH ABI (the
# game's code follows the MSVC EH model instead), calls clang synthesizes or
# substitutes (bzero for memset(p, 0, n), stack protector, unwinder hooks), and
# terminate paths. Positional matching tends to pair them with unrelated MSVC
# helpers that sit in the same cold paths. Also libc++'s std:: (std::string,
# std::vector, ...): the Windows side is MSVC's STL, whose objects have another
# layout, so its translated copies must keep running on its own objects.
NEVER_BIND = re.compile(r"^(___cxa_|__Unwind_|___gxx_personality|___stack_chk_|___chkstk_darwin$|_bzero$|"
                        r"___clang_call_terminate$|__ZSt9terminatev$|_OUTLINED_FUNCTION_|.*\.cold\.\d+$|"
                        r"__ZN?K?St3__1|__ZNSt3__1|__ZNKSt3__1)")

GENERATED = re.compile(r"_m[0-9A-F]{40}|_t[0-9A-F]{40}|_AdjustorThunk$|^_?U3C|_gshared$")


def read_str(get, addr: int) -> str | None:
    """A C or UTF-16LE string literal at addr, or None."""
    try:
        b = get(addr, 256)
    except Exception:
        return None
    if len(b) >= 4 and b[1] == 0 and 32 <= b[0] < 127 and b[3] == 0:
        out = []
        for i in range(0, len(b) - 1, 2):
            c = b[i] | b[i + 1] << 8
            if c == 0:
                break
            if not (32 <= c < 127 or c in (9, 10, 13)):
                return None
            out.append(chr(c))
        s = "".join(out)
    else:
        end = b.find(b"\0")
        if end < 0:
            return None
        raw = b[:end]
        if any(not (32 <= c < 127 or c in (9, 10, 13)) for c in raw):
            return None
        s = raw.decode()
    if len(s) < 5 or sum(ch.isalpha() for ch in s) < 3:
        return None
    # assert and "not implemented" messages embed the build machine's path:
    # keep it from the il2cpp tree on, with forward slashes
    return _PATH.sub(lambda m: m.group(1).replace("\\", "/"), s)


_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/][^'\"\n]*?[\\/]il2cpp[\\/]((?:libil2cpp|external)[\\/][^\s'\"():]*)")


# ===================================================================== native
class NativeGraph:
    """Every non-generated function of the arm64 build: callees and strings.
    Functions are keyed by symbol name; a local name that occurs more than once
    (static helpers in different files) gets "@<address>" appended."""

    def __init__(self, dylib: Path):
        objdump = subprocess.run(["xcrun", "-f", "llvm-objdump"], capture_output=True, text=True).stdout.strip()
        self.data = dylib.read_bytes()
        if struct.unpack_from("<I", self.data, 0)[0] != 0xFEEDFACF:
            raise ValueError(f"{dylib}: expected a thin 64-bit Mach-O")
        from bind_runtime import native_stubs  # noqa: WPS433 (shared helper)
        stubs = native_stubs(objdump, dylib)
        self.imports = set(stubs.values())
        head = re.compile(r"^([0-9a-f]+) <(.+)>:$")
        call = re.compile(r"\t(bl|b)\t0x([0-9a-f]+) <([^>]+)>$")
        adrp = re.compile(r"\tadrp\t(x\d+), 0x([0-9a-f]+)")
        add = re.compile(r"\tadd\t(x\d+), (x\d+), #0x([0-9a-f]+)$")
        names: dict[int, str] = {}            # every function start -> raw name
        raw: dict[int, list[int]] = {}        # kept function -> callee addresses
        strings: dict[int, set[str]] = {}
        ends: dict[int, int] = {}
        proc = subprocess.Popen([objdump, "-d", "--no-show-raw-insn", str(dylib)],
                                stdout=subprocess.PIPE, text=True, errors="replace")
        cur, last, pages = None, 0, {}
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.rstrip()
            if line.endswith(">:") and line[:1] in "0123456789abcdef":
                if cur is not None:
                    ends[cur] = last
                m = head.match(line)
                if not m:
                    cur = None
                    continue
                addr, name = int(m.group(1), 16), m.group(2)
                names[addr] = name
                keep = name.startswith("_OUTLINED_FUNCTION_") or not GENERATED.search(name)
                cur = addr if keep else None
                if cur is not None:
                    raw[cur], strings[cur], pages, last = [], set(), {}, addr
                continue
            if cur is None:
                continue
            colon = line.find(":")
            if colon > 0:
                try:
                    last = int(line[:colon].strip(), 16) + 4
                except ValueError:
                    pass
            m = call.search(line)
            if m:
                if "+" not in m.group(3) or int(m.group(2), 16) in stubs:
                    t = int(m.group(2), 16)
                    if t != cur:
                        raw[cur].append(t)
                continue
            m = adrp.search(line)
            if m:
                pages[m.group(1)] = int(m.group(2), 16)
                continue
            m = add.search(line)
            if m and m.group(2) in pages:
                st = read_str(self._get, pages[m.group(2)] + int(m.group(3), 16))
                if st:
                    strings[cur].add(st)
        if cur is not None:
            ends[cur] = last
        proc.wait()

        count = collections.Counter(names.values())
        key = {a: (n if count[n] == 1 else f"{n}@{a:x}") for a, n in names.items()}
        key.update(stubs)
        outlined = {a for a in raw if names[a].startswith("_OUTLINED_FUNCTION_")}
        # hot/cold splitting: "f.cold.N" is part of f, never a function of its own
        cold = {a for a in raw if re.search(r"\.cold\.\d+$", names[a])}
        by_name = {n: a for a, n in names.items() if count[n] == 1}
        for a in cold:
            parent = by_name.get(re.sub(r"\.cold\.\d+$", "", names[a]))
            if parent in raw:
                strings[parent] |= strings[a]
        outlined |= cold

        def expand(addrs, depth=0):
            out = []
            for t in addrs:
                if t in outlined and depth < 3:
                    out.extend(expand(raw[t], depth + 1))
                elif t in key and t not in outlined:
                    out.append(key[t])
            return out

        self.callees: dict[str, list[str]] = {}
        self.strings: dict[str, set[str]] = {}
        self.size: dict[str, int] = {}
        self.addr: dict[str, int] = {}
        for a in raw:
            if a in outlined:
                continue
            k = key[a]
            self.callees[k] = expand(raw[a])
            self.strings[k] = strings[a] | {x for t in raw[a] if t in outlined for x in strings[t]}
            self.size[k] = ends.get(a, a) - a
            self.addr[k] = a
        self.unique = {k for k in self.callees if "@" not in k}
        self.source_file: dict[str, str] = {}
        r = subprocess.run(["nm", "-pa", str(dylib)], capture_output=True, text=True, errors="replace")
        cur_so, by_addr = None, {a: key[a] for a in raw if a not in outlined}
        for line in r.stdout.splitlines():
            parts = line.split(None, 5)
            if len(parts) >= 6 and parts[4] == "SO" and parts[5].endswith((".cpp", ".c", ".mm", ".m", ".cc")):
                cur_so = parts[5]
            elif len(parts) >= 6 and parts[4] == "FUN" and cur_so:
                k = by_addr.get(int(parts[0], 16))
                if k:
                    self.source_file[k] = cur_so

    def _get(self, addr: int, n: int) -> bytes:
        # __TEXT of a dylib starts at vmaddr 0 / file offset 0
        if not 0 < addr < len(self.data):
            raise ValueError
        return self.data[addr: addr + n]


# ==================================================================== windows
class WinGraph:
    """Every pdata function of the Windows .text section: callees, strings."""

    def __init__(self, prog, text_lo: int, text_hi: int, extra_starts=()):
        img = prog.img
        self.callees: dict[int, list[int]] = {}
        self.strings: dict[int, set[str]] = {}
        self.size: dict[int, int] = {}
        import bisect
        starts = sorted(prog.bounds)
        todo = [va for va in prog.bounds if text_lo <= va < text_hi] + list(extra_starts)
        # real functions: unwind-info starts and call targets (jump targets
        # outside a function are mostly MSVC's split-off cold fragments)
        chained = {img.base + r for r in img.pe.chained_functions()}
        iat = {img.base + r: n for r, n in img.pe.iat_slots().items()}
        writable = [(img.base + x["va"], img.base + x["va"] + max(x["vsize"], x["rsize"]))
                    for x in img.pe.sections if x["write"] and not x["exec"]]
        self.imports: dict[int, set[str]] = {}
        self.globals_rw: dict[int, int] = {}
        self.tls: set[int] = set()
        self.indirect: dict[int, int] = {}
        self.argw: dict[int, tuple] = {}     # width in bytes of the first read of rcx, rdx, r8, r9
        self.gread: dict[int, set[int]] = {}     # writable globals each function reads
        self.gwrite: dict[int, set[int]] = {}    # ... and writes
        self.cpuid: set[int] = set()             # functions that run cpuid (CPU feature detection)
        self.gaddr: dict[int, set[int]] = {}     # writable globals whose address each function takes
        # helpers outside the calling convention (__chkstk takes its size in
        # rax): no C function can stand in for them
        self.nonstd: set[int] = set()
        info = I.InstructionInfoFactory()
        ARGS = (R.RCX, R.RDX, R.R8, R.R9)
        READ = {I.OpAccess.READ, I.OpAccess.COND_READ, I.OpAccess.READ_WRITE, I.OpAccess.READ_COND_WRITE}
        WRITE = {I.OpAccess.WRITE, I.OpAccess.COND_WRITE}
        self.real = set(todo) - chained
        self.fragments = chained
        self._starts = starts
        self._bounds = prog.bounds
        get = img.read
        while todo:
            va = todo.pop()
            if va in self.callees or not (text_lo <= va < text_hi):
                continue
            end = prog.bounds.get(va)
            if end is not None:
                instrs, _, _ = prog.walk(va)
            else:
                # no unwind info (a frameless leaf): decode up to the next
                # function start, never following a jump out of that range
                i = bisect.bisect_right(starts, va)
                limit = min(starts[i] if i < len(starts) else text_hi, va + 0x1000)
                instrs = self._leaf_walk(img, va, limit)
            cs, ss = [], set()
            imps, grw, ind = set(), 0, 0
            gr, gw, ga = set(), set(), set()
            widths, written = [None] * 4, set()
            for a in sorted(instrs)[:64]:        # prologue region, in address order
                ins = instrs[a]
                if ins.flow_control != FC.NEXT and ins.flow_control != FC.CONDITIONAL_BRANCH:
                    break
                zeroing = ins.op_count == 2 and ins.op0_kind == K.REGISTER and ins.op1_kind == K.REGISTER \
                    and ins.op0_register == ins.op1_register and ins.mnemonic in (M.XOR, M.SUB)
                for ur in info.info(ins).used_registers():
                    full = I.RegisterExt.full_register(ur.register)
                    if full == R.RAX and ins.mnemonic != M.PUSH:
                        if ur.access in READ and not zeroing and full not in written:
                            self.nonstd.add(va)
                        if ur.access in WRITE or ur.access == I.OpAccess.READ_WRITE or zeroing:
                            written.add(full)
                        continue
                    if full not in ARGS:
                        continue
                    k = ARGS.index(full)
                    if ur.access in READ and not zeroing and full not in written and widths[k] is None:
                        widths[k] = I.RegisterExt.size(ur.register)
                    if ur.access in WRITE or ur.access == I.OpAccess.READ_WRITE or zeroing:
                        written.add(full)
            for a in sorted(instrs):
                ins = instrs[a]
                fc = ins.flow_control
                if ins.memory_base == R.RIP and ins.op_count:
                    t = ins.memory_displacement
                    if t in iat:
                        imps.add(iat[t])
                    elif ins.mnemonic == M.LEA and any(lo_ <= t < hi_ for lo_, hi_ in writable):
                        ga.add(t)
                    elif ins.mnemonic != M.LEA and any(lo_ <= t < hi_ for lo_, hi_ in writable):
                        grw += 1
                        acc = info.info(ins).used_memory()
                        if any(u.access in WRITE or u.access in (I.OpAccess.READ_WRITE, I.OpAccess.READ_COND_WRITE)
                               for u in acc):
                            gw.add(t)
                        else:
                            gr.add(t)
                if ins.mnemonic == M.CPUID:
                    self.cpuid.add(va)
                # gs:[0x8]/gs:[0x10] (stack bounds, read by __chkstk) come from
                # the runtime's fake TEB; any other TEB access is thread state
                if ins.segment_prefix in (R.GS, R.FS) and not (
                        ins.memory_base == R.NONE and ins.memory_displacement in (0x8, 0x10)):
                    self.tls.add(va)
                if fc in (FC.INDIRECT_CALL, FC.INDIRECT_BRANCH) and not (
                        ins.memory_base == R.RIP and ins.memory_displacement in iat) and \
                        not (fc == FC.INDIRECT_BRANCH and ins.ip in prog.jtables):
                    ind += 1
                if fc in (FC.CALL, FC.UNCONDITIONAL_BRANCH) and ins.op0_kind == K.NEAR_BRANCH64:
                    t = ins.near_branch_target
                    inside = (t in instrs) if end is None else (va <= t < end)
                    if t != va and (fc == FC.CALL or t in prog.bounds or not inside):
                        cs.append(t)
                        if fc == FC.CALL and t not in chained:
                            self.real.add(t)
                        if t not in self.callees:
                            todo.append(t)
                elif ins.mnemonic == M.LEA and ins.memory_base == R.RIP:
                    t = ins.memory_displacement
                    if not img.is_code(t):
                        s = read_str(get, t)
                        if s:
                            ss.add(s)
            self.callees[va] = cs
            self.strings[va] = ss
            self.size[va] = (end - va) if end else (max(instrs) - va + 1 if instrs else 0)
            self.imports[va], self.globals_rw[va], self.indirect[va] = imps, grw, ind
            self.gread[va], self.gwrite[va], self.gaddr[va] = gr, gw, ga
            self.argw[va] = tuple(widths)

        # fold split-off fragments back into the functions that jump to them
        def expand(cs, depth=0):
            out = []
            for t in cs:
                if t in chained and depth < 4:
                    out.extend(expand(self.callees.get(t, ()), depth + 1))
                else:
                    out.append(t)
            return out
        def frag_closure(f, seen):
            for t in self.callees.get(f, ()):
                if t in chained and t not in seen:
                    seen.add(t)
                    frag_closure(t, seen)
            return seen
        for f in list(self.callees):
            if f not in chained and any(t in chained for t in self.callees[f]):
                for t in frag_closure(f, set()):
                    self.imports[f] |= self.imports.get(t, set())
                    self.globals_rw[f] += self.globals_rw.get(t, 0)
                    self.indirect[f] += self.indirect.get(t, 0)
                    self.gread[f] |= self.gread.get(t, set())
                    self.gwrite[f] |= self.gwrite.get(t, set())
                    self.gaddr[f] |= self.gaddr.get(t, set())
                    self.strings[f] = self.strings.get(f, set()) | self.strings.get(t, set())
                    if t in self.cpuid:
                        self.cpuid.add(f)
                    if t in self.tls:
                        self.tls.add(f)
                self.callees[f] = expand(self.callees[f])
        for f in chained:
            self.callees.pop(f, None)
            self.strings.pop(f, None)   # a string in a cold fragment belongs to its function

    def inside(self, va: int) -> bool:
        """va lies strictly inside another function's unwind range (a label in
        its body, not an entry)."""
        import bisect
        i = bisect.bisect_right(self._starts, va) - 1
        return i >= 0 and self._starts[i] < va < self._bounds.get(self._starts[i], 0)

    @staticmethod
    def _leaf_walk(img, entry: int, limit: int) -> dict:
        instrs, work = {}, [entry]
        while work:
            va = work.pop()
            while entry <= va < limit and va not in instrs and img.is_code(va):
                ins = img.decode(va)
                instrs[va] = ins
                fc = ins.flow_control
                if ins.mnemonic == M.INT3 or fc in (FC.RETURN, FC.INDIRECT_BRANCH, FC.INTERRUPT):
                    break
                if fc == FC.UNCONDITIONAL_BRANCH:
                    t = ins.near_branch_target if ins.op0_kind == K.NEAR_BRANCH64 else None
                    if t is not None and entry <= t < limit:
                        va = t
                        continue
                    break
                if fc == FC.CONDITIONAL_BRANCH and ins.op0_kind == K.NEAR_BRANCH64:
                    work.append(ins.near_branch_target)
                va = ins.next_ip
        return instrs


# =================================================================== matching
def unique_string_anchors(wg: WinGraph, ng: NativeGraph) -> dict[int, str]:
    w_by = collections.defaultdict(set)
    n_by = collections.defaultdict(set)
    for f, ss in wg.strings.items():
        for s in ss:
            w_by[s].add(f)
    for f, ss in ng.strings.items():
        for s in ss:
            n_by[s].add(f)
    votes: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    for s, wf in w_by.items():
        nf = n_by.get(s)
        if nf and len(wf) == 1 and len(nf) == 1:
            votes[next(iter(wf))][next(iter(nf))] += 1
    out = {}
    taken = collections.Counter()
    for w, c in votes.items():
        if len(c) == 1:
            out[w] = next(iter(c))
            taken[out[w]] += 1
    return {w: s for w, s in out.items() if taken[s] == 1}


def lcs(a: list, b: list):
    n, m = len(a), len(b)
    if not n or not m or n * m > 250_000:
        return []
    L = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        Li, Li1 = L[i], L[i + 1]
        ai = a[i]
        for j in range(m - 1, -1, -1):
            Li[j] = Li1[j + 1] + 1 if ai is not None and ai == b[j] else max(Li1[j], Li[j + 1])
    i = j = 0
    out = []
    while i < n and j < m:
        if a[i] is not None and a[i] == b[j]:
            out.append((i, j)); i += 1; j += 1
        elif L[i + 1][j] >= L[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def _near(ng: NativeGraph, s: str, memo: dict) -> set[str]:
    """Callees of s up to two levels deep."""
    if s not in memo:
        n1 = set(ng.callees.get(s, ()))
        n2 = set()
        for t in n1:
            n2.update(ng.callees.get(t, ()))
        memo[s] = n1 | n2
    return memo[s]


def consistency(w: int, s: str, m: dict[int, str], wg: WinGraph, ng: NativeGraph,
                memo: dict | None = None) -> tuple[int, int]:
    """(agreeing, checked) over the matched callees t of w: m[t] is reached
    from s within two calls, or m[t] was inlined into s (they share callees)."""
    memo = {} if memo is None else memo
    near = _near(ng, s, memo)
    n1 = set(ng.callees.get(s, ()))
    checked = agree = 0
    for t in set(wg.callees.get(w, ())):
        if t not in m:
            continue
        checked += 1
        st = m[t]
        if st in near or (n1 and n1 & set(ng.callees.get(st, ()))):
            agree += 1
    return agree, checked


def size_ok(w: int, s: str, wg: WinGraph, ng: NativeGraph) -> bool:
    """x64 and arm64 sizes of one function stay within a factor of 3
    (small functions are exempt: prologues dominate them)."""
    a, b = wg.size.get(w, 0), ng.size.get(s, 0)
    if a < 96 or b < 96 or not a or not b:
        return True
    return 1 / 3 <= a / b <= 3


def bottom_up(m: dict[int, str], wg: WinGraph, ng: NativeGraph) -> int:
    """Match w to the one unmatched native function whose callee set equals
    the names of w's callees (all of which must be matched)."""
    rev = set(m.values())
    by_sig: dict[frozenset, list[str]] = collections.defaultdict(list)
    for sym, cs in ng.callees.items():
        if sym not in rev and cs and not NEVER_BIND.match(sym):
            by_sig[frozenset(cs)].append(sym)
    cand: dict[int, str] = {}
    claimed = collections.Counter()
    for w, cs in wg.callees.items():
        if w in m or w not in wg.real or not cs or any(t not in m for t in cs):
            continue
        hit = by_sig.get(frozenset(m[t] for t in cs)) or []
        if len(hit) > 1:   # same callees: keep the one of similar size
            ws = max(wg.size.get(w, 0), 1)
            hit = [h for h in hit if 0.5 <= max(ng.size.get(h, 0), 1) / ws <= 2]
        if len(hit) == 1 and size_ok(w, hit[0], wg, ng):
            cand[w] = hit[0]
            claimed[hit[0]] += 1
    n = 0
    for w, sym in cand.items():
        if claimed[sym] == 1:
            m[w] = sym; n += 1
    return n


def propagate(m: dict[int, str], wg: WinGraph, ng: NativeGraph, log=print) -> dict[int, str]:
    rev = {s: w for w, s in m.items()}
    nonstd = getattr(wg, "nonstd", set())
    for rnd in range(1, 30):
        votes: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
        for w, s in list(m.items()):
            wc = [t for t in dict.fromkeys(wg.callees.get(w, ()))]
            nc = [t for t in dict.fromkeys(ng.callees.get(s, ()))]
            if not wc or not nc:
                continue
            al = lcs([m.get(t) for t in wc], nc)
            anchors = [(-1, -1)] + al + [(len(wc), len(nc))]
            for (i0, j0), (i1, j1) in zip(anchors, anchors[1:]):
                gw = [wc[i] for i in range(i0 + 1, i1) if wc[i] not in m and wc[i] not in nonstd]
                gn = [nc[j] for j in range(j0 + 1, j1) if nc[j] not in rev]
                if len(gw) == 1 and len(gn) == 1:
                    votes[gw[0]][gn[0]] += 2
                elif gw and gn and len(gw) <= 8 and len(gn) <= 8:
                    # pair by shared string literals inside the gap
                    for a in gw:
                        sa = wg.strings.get(a, set())
                        if not sa:
                            continue
                        best = [(len(sa & ng.strings.get(b, set())), b) for b in gn]
                        best.sort(reverse=True)
                        if best[0][0] and (len(best) == 1 or best[0][0] > best[1][0]):
                            votes[a][best[0][1]] += 1
            # a matched function whose only callee is unmatched (wrappers)
            if len(wc) == 1 and wc[0] not in m and wc[0] not in nonstd and len(nc) == 1 and nc[0] not in rev:
                votes[wc[0]][nc[0]] += 1
        added = 0
        claimed = collections.Counter()
        cand = {}
        for w, c in votes.items():
            (s, k), *rest = c.most_common(2)
            if rest and rest[0][1] * 2 > k:
                continue
            cand[w] = s
            claimed[s] += 1
        for w, s in cand.items():
            if claimed[s] == 1 and s not in rev and size_ok(w, s, wg, ng) and not NEVER_BIND.match(s):
                m[w] = s; rev[s] = w; added += 1
        bu = bottom_up(m, wg, ng)
        rev = {s: w for w, s in m.items()}
        added += bu
        log(f"    propagation round {rnd}: {len(m):,} runtime functions matched ({added:+,}, "
            f"{bu} bottom-up)")
        if not added:
            break
    return m


def params(demangled: str) -> list[str] | None:
    """Top-level parameter types of a demangled C++ function name."""
    if not demangled.endswith(")"):
        return None
    depth, i = 0, len(demangled) - 1
    while i >= 0:
        c = demangled[i]
        depth += c == ")"
        depth -= c == "("
        if depth == 0:
            break
        i -= 1
    inner = demangled[i + 1:-1]
    if not inner or inner == "void":
        return []
    out, depth, cur = [], 0, ""
    for c in inner:
        if c in "<(":
            depth += 1
        elif c in ">)":
            depth -= 1
        if c == "," and depth == 0:
            out.append(cur.strip()); cur = ""
        else:
            cur += c
    out.append(cur.strip())
    return out


def signature_conflict(w: int, demangled: str, wg: WinGraph) -> bool:
    """True when a pointer parameter of the native function is read as a
    narrow (8/16/32-bit) register by the Windows function, whether or not the
    native function takes a hidden `this` first."""
    ps = params(demangled)
    widths = wg.argw.get(w)
    if ps is None or not widths:
        return False

    def bad(plist):
        for k, ptype in enumerate(plist[:4]):
            if ("*" in ptype or "&" in ptype) and widths[k] is not None and widths[k] < 8:
                return True
        return False

    return bad(ps) and bad(["this*"] + ps)


def neighborhood(m: dict[int, str], wg: WinGraph, ng: NativeGraph, rounds: int = 40,
                 min_score: float = 2.0, log=print) -> dict[int, str]:
    """Match islands that positional alignment can't reach (their neighbours
    were inlined differently on the two sides). Candidates for an unmatched w
    are the unmatched native callees (two levels: clang inlines more) and
    callers of the native twins of w's matched callers and callees. A pair
    scores one point per matched edge that agrees (half for a callee two
    levels down), plus shared strings, minus a size mismatch; w and s are
    paired when each is the other's best by a clear margin.
    Locality: MSVC lays .text out by object file, so a pair whose native source
    file is not among those of the matched functions next to w (by address) is
    refused; with no source file to compare, a higher score is required."""
    import bisect
    srcf = getattr(ng, "source_file", {})

    def locality(w, s, keys):
        f = srcf.get(s)
        if not f:
            return None
        i = bisect.bisect_left(keys, w)
        near_w = [keys[j] for j in range(max(0, i - 3), min(len(keys), i + 3))
                  if keys[j] != w and abs(keys[j] - w) <= 0x4000]
        files = {srcf.get(m[x]) for x in near_w} - {None}
        return (f in files) if files else None
    wcallers: dict[int, set[int]] = collections.defaultdict(set)
    for f, cs in wg.callees.items():
        for t in cs:
            wcallers[t].add(f)
    ncallers: dict[str, set[str]] = collections.defaultdict(set)
    for f, cs in ng.callees.items():
        for t in cs:
            ncallers[t].add(f)
    wce = {f: set(cs) for f, cs in wg.callees.items()}
    nce = {f: set(cs) for f, cs in ng.callees.items()}
    nonstd = getattr(wg, "nonstd", set())
    memo: dict[str, tuple[set, set]] = {}

    def near(s):
        if s not in memo:
            a, b = nce.get(s, set()), set()
            for t in a:
                b |= nce.get(t, set())
            memo[s] = (a, b)
        return memo[s]

    def score(w, s):
        n1, n2 = near(s)
        sc = 0.0
        for t in wce.get(w, ()):
            st = m.get(t)
            if st is not None:
                sc += 1 if st in n1 else 0.5 if st in n2 else 0
        # callers: the share that agrees (hubs such as fail-fast helpers have
        # many callers, and counting them one by one adds up coincidences)
        nc = ncallers.get(s, set())
        mc = [c for c in wcallers.get(w, ()) if c in m]
        if mc and nc:
            agree = sum(1 for c in mc if m[c] in nc)
            sc += 3.0 * agree / max(len(mc), len(nc))
        a, b = wg.strings.get(w, set()), ng.strings.get(s, set())
        if a and b:
            sc += 2 * len(a & b) / len(a | b)
            if not (a & b) and len(a) >= 2 and len(b) >= 2:
                sc -= 1
        if not size_ok(w, s, wg, ng):
            sc -= 2
        return sc

    for rnd in range(1, rounds + 1):
        rev = set(m.values())
        cand: dict[int, set[str]] = collections.defaultdict(set)
        for w, s in m.items():
            n1, n2 = near(s)
            for uw, un in (([t for t in wce.get(w, ()) if t not in m and t in wg.callees and t not in nonstd],
                            [t for t in n1 | n2 if t not in rev and t in ng.callees]),
                           ([c for c in wcallers.get(w, ()) if c not in m and c not in nonstd],
                            [c for c in ncallers.get(s, ()) if c not in rev])):
                un = [t for t in un if not NEVER_BIND.match(t)]
                if uw and un and len(uw) * len(un) <= 400:
                    for a in uw:
                        cand[a].update(un)
        best_w: dict[int, tuple[float, str]] = {}
        best_s: dict[str, tuple[float, int | None]] = {}
        keys = sorted(m)
        for w, ss in cand.items():
            sc = sorted(((score(w, s), s) for s in ss), reverse=True)
            top, s = sc[0]
            loc = locality(w, s, keys)
            if loc is False or (loc is None and top < min_score + 1):
                continue
            if top >= min_score and top >= (sc[1][0] if len(sc) > 1 else 0.0) + 1.0:
                best_w[w] = (top, s)
                prev = best_s.get(s)
                best_s[s] = (top, w) if prev is None or prev[0] < top else (top, None) if prev[0] == top else prev
        added = 0
        for w, (top, s) in best_w.items():
            if best_s.get(s, (0, None))[1] == w:
                m[w] = s
                added += 1
        log(f"    neighbourhood round {rnd}: {len(m):,} runtime functions matched (+{added})")
        if not added:
            break
    return m


def constant_globals(wg: WinGraph, initial_q) -> set[int]:
    """Writable globals the recompiled game may read from the file image as is:
      - CPU feature flags: written only by code that runs cpuid (CRT start-up,
        which never runs here), never address-taken. Their initial values are
        the CRT's safe defaults (baseline SSE2 paths).
      - the /GS stack cookie and its complement (default 0x2B992DDFA232):
        functions only compare it with itself."""
    writers: dict[int, set[int]] = collections.defaultdict(set)
    taken: dict[int, set[int]] = collections.defaultdict(set)
    for f, g in wg.gwrite.items():
        for a in g:
            writers[a].add(f)
    for f, g in wg.gaddr.items():
        for a in g:
            taken[a].add(f)
    read = set().union(*wg.gread.values()) if wg.gread else set()
    out = {a for a in read | set(writers) if writers[a] and writers[a] <= wg.cpuid and taken[a] <= wg.cpuid}
    out |= {a for a in read if initial_q(a) in (0x2B992DDFA232, 0xFFFFD466D2205DCD)}
    return out


def validate(m: dict[int, str], wg: WinGraph, ng: NativeGraph, keep: set[int],
             demangled: dict[str, str] | None = None) -> tuple[dict, list]:
    """Drop pairs whose matched callees mostly disagree. Pairs in keep (exports
    named on both sides) stay. Repeats until stable."""
    dropped = []
    memo: dict = {}
    while True:
        bad = []
        for w, s in m.items():
            if w in keep:
                continue
            if w in getattr(wg, "nonstd", ()):
                bad.append((w, s, -3, -3))      # takes arguments outside the calling convention
                continue
            if w in getattr(wg, "fragments", ()) or (w % 16 and w not in wg.real) or wg.inside(w):
                # inside another function (MSVC aligns x64 functions to 16):
                # code jumps there within its parent's frame, so a call can't replace it
                bad.append((w, s, -4, -4))
                continue
            if any(t != w and m.get(t) == s for t in wg.callees.get(w, ())):
                bad.append((w, s, -1, -1))      # w calls the real s: w is a wrapper
                continue
            if demangled and signature_conflict(w, demangled.get(s, ""), wg):
                bad.append((w, s, -2, -2))      # pointer parameter read as a narrow value
                continue
            agree, checked = consistency(w, s, m, wg, ng, memo)
            if (checked >= 1 and agree == 0) or (checked >= 3 and agree * 2 < checked):
                bad.append((w, s, agree, checked))
        if not bad:
            return m, dropped
        for w, s, a, c in bad:
            del m[w]
            dropped.append({"va": f"{w:#x}", "symbol": s, "agree": a, "checked": c})


# imports reached only on failure paths: the CRT's _raise_exc raises a
# floating-point exception only when one is unmasked (never, by default)
FAIL_ONLY_IMPORTS = {"KERNEL32.dll!RaiseException"}


def classify(wg: WinGraph, bound: set[int], game_lo: int = 0, game_hi: int = 0,
             constant: set[int] = frozenset(), generated_end: int = 0) -> dict[int, str]:
    """For every Windows function: how the recompiled game may call it.
      bound    - matched to a native function: call that instead
      pure     - touches only its arguments (no writable globals, no thread
                 state, no imports, no indirect calls) and calls only pure or
                 bound functions: the translated copy is safe to run
      indirect - like pure but calls through pointers (vtables, delegates,
                 method pointers): safe if those point to game or bound code
      unsafe   - reaches Windows runtime state or Win32: must be bound
    Translated game code is bound too: the game section, and the start of
    .text up to generated_end, where the linker put generated code (COMDAT).
    Globals in constant (see constant_globals) are not runtime state."""
    state: dict[int, str] = {}
    root: dict[int, int] = {}      # unsafe function -> a directly unsafe function it reaches
    order = ("pure", "indirect", "unsafe")

    def visit(f, stack):
        if f in bound or game_lo <= f < game_hi or f < generated_end:
            state[f] = "bound"  # matched runtime function, or translated game code
            return "bound"
        if f in state:
            return state[f]
        if f in stack or f not in wg.callees:
            return "unsafe" if f not in wg.callees else "pure"   # recursion: decided by the rest
        stack.add(f)
        gl = getattr(wg, "gread", {}).get(f, set()) | getattr(wg, "gwrite", {}).get(f, set())
        live = (gl - constant) if gl or not wg.globals_rw.get(f) else {0}
        if (wg.imports.get(f, set()) - FAIL_ONLY_IMPORTS) or live or f in wg.tls:
            r = "unsafe"
            root[f] = f
        else:
            r = "indirect" if wg.indirect.get(f) else "pure"
            for t in wg.callees[f]:
                c = visit(t, stack)
                if c != "bound" and order.index(c) > order.index(r):
                    r = c
                if r == "unsafe":
                    root[f] = root.get(t, t)
                    break
        stack.discard(f)
        state[f] = r
        return r

    import sys
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))
    for f in list(wg.callees):
        visit(f, set())
    for f in bound:
        state[f] = "bound"
    classify.root = root
    return state



_WIDTH = {"bool": 1, "char": 1, "signed char": 1, "unsigned char": 1, "short": 2, "unsigned short": 2,
          "char16_t": 2, "int": 4, "unsigned int": 4, "long": 8, "unsigned long": 8, "long long": 8,
          "unsigned long long": 8, "float": 0, "double": 0}


def evidence(m: dict[int, str], source: dict[int, str], wg: WinGraph, ng: NativeGraph,
             demangled: dict[str, str]) -> dict:
    """Signals the matcher did not use to accept a pair."""
    st_both = st_overlap = 0
    no_overlap, aw_bad = [], []
    for w, s in m.items():
        if source.get(w) == "string":
            continue
        a, b = wg.strings.get(w, set()), ng.strings.get(s, set())
        if a and b:
            st_both += 1
            st_overlap += bool(a & b)
            if not a & b:
                no_overlap.append((f"{w:#x}", s, sorted(a)[:2], sorted(b)[:2]))
    aw_checked = aw_ok = 0
    for w, s in m.items():
        ps = params(demangled.get(s, ""))
        widths = wg.argw.get(w)
        if not ps or not widths:
            continue
        ints = [p for p in ps if p not in ("float", "double")][:4]
        known = 0
        ok = True
        for k, p in enumerate(ps[:4]):
            wid = widths[k]
            if wid is None:
                continue
            want = 8 if ("*" in p or "&" in p) else _WIDTH.get(p.replace("const ", "").strip())
            if not want:
                continue
            known += 1
            ok &= (wid == want) or (want < 8 and wid <= 8 and wid >= want)
        if known:
            aw_checked += 1
            aw_ok += ok
            if not ok:
                aw_bad.append((f"{w:#x}", demangled.get(s, s), widths))
    return {"string_pairs": st_both, "string_overlap": st_overlap,
            "argwidth_pairs": aw_checked, "argwidth_consistent": aw_ok,
            "string_mismatches": no_overlap, "argwidth_mismatches": aw_bad}
