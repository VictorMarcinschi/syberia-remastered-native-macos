#!/usr/bin/env python3
"""Name the Windows IL2CPP runtime functions that the game's code calls, by
matching them to the native arm64 runtime built in stage 3.

How: the game's GameAssembly.dll contains IL2CPP's translation of mscorlib,
and so does the stage-3 probe build (same IL2CPP version, but with symbols).
Methods are paired across the two builds by identity, read from each side's
global-metadata.dat. Inside each pair the calls into the runtime are lined up,
and every aligned position votes for "Windows address W is native function S".

Inputs are the user's own files plus the stage-3 output, all in the work dir;
the result is written there too (never into this repository).

    .venv/bin/python -I recomp/bind_runtime.py
"""
from __future__ import annotations

import collections
import json
import re
import shlex
import struct
import subprocess
import sys
import time
from pathlib import Path

from iced_x86 import FlowControl as FC
from iced_x86 import OpKind as K
import iced_x86 as I

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "recomp"))
sys.path.insert(0, str(REPO / "tools"))
import x64recomp as X  # noqa: E402
import ehinfo  # noqa: E402


def load_env(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = shlex.split(v)[0] if v else ""
    return env


# ================================================================ metadata (v31)
HEADER_FIELDS = [
    "sanity", "version", "stringLiteralOffset", "stringLiteralSize", "stringLiteralDataOffset",
    "stringLiteralDataSize", "stringOffset", "stringSize", "eventsOffset", "eventsSize",
    "propertiesOffset", "propertiesSize", "methodsOffset", "methodsSize",
    "parameterDefaultValuesOffset", "parameterDefaultValuesSize", "fieldDefaultValuesOffset",
    "fieldDefaultValuesSize", "fieldAndParameterDefaultValueDataOffset",
    "fieldAndParameterDefaultValueDataSize", "fieldMarshaledSizesOffset", "fieldMarshaledSizesSize",
    "parametersOffset", "parametersSize", "fieldsOffset", "fieldsSize", "genericParametersOffset",
    "genericParametersSize", "genericParameterConstraintsOffset", "genericParameterConstraintsSize",
    "genericContainersOffset", "genericContainersSize", "nestedTypesOffset", "nestedTypesSize",
    "interfacesOffset", "interfacesSize", "vtableMethodsOffset", "vtableMethodsSize",
    "interfaceOffsetsOffset", "interfaceOffsetsSize", "typeDefinitionsOffset", "typeDefinitionsSize",
    "imagesOffset", "imagesSize", "assembliesOffset", "assembliesSize",
]
TYPEDEF_SIZE, METHOD_SIZE, PARAM_SIZE, IMAGE_SIZE = 88, 36, 12, 40


class Metadata:
    """Just enough of global-metadata.dat v31 to identify methods."""

    def __init__(self, path: Path):
        d = self.d = path.read_bytes()
        h = dict(zip(HEADER_FIELDS, struct.unpack_from(f"<{len(HEADER_FIELDS)}i", d, 0)))
        if h["sanity"] != -0x0544E451 and (h["sanity"] & 0xFFFFFFFF) != 0xFAB11BAF:
            raise ValueError(f"{path}: not IL2CPP metadata")
        if h["version"] != 31:
            raise ValueError(f"{path}: metadata v{h['version']}, expected 31")
        for name, size in (("typeDefinitions", TYPEDEF_SIZE), ("methods", METHOD_SIZE),
                           ("parameters", PARAM_SIZE), ("images", IMAGE_SIZE)):
            if h[name + "Size"] % size:
                raise ValueError(f"{path}: {name} section size doesn't fit the v31 layout")
        self.h = h

        def table(name, size, fmt):
            off, n = h[name + "Offset"], h[name + "Size"] // size
            return [struct.unpack_from(fmt, d, off + i * size) for i in range(n)]

        # TypeDefinition: 16 x int32, 8 x uint16, bitfield, token
        self.types = table("typeDefinitions", TYPEDEF_SIZE, "<16i8H2I")
        # MethodDefinition: name, declaringType, returnType, returnParameterToken,
        # parameterStart, genericContainerIndex, token, flags, iflags, slot, parameterCount
        self.methods = table("methods", METHOD_SIZE, "<iiiIiiIHHHH")
        self.params = table("parameters", PARAM_SIZE, "<iIi")
        self.images = table("images", IMAGE_SIZE, "<iiiIiIiIiI")
        n_nested = h["nestedTypesSize"] // 4
        nested = struct.unpack_from(f"<{n_nested}i", d, h["nestedTypesOffset"])
        self.parent = {}
        for ti, t in enumerate(self.types):
            start, cnt = t[12], t[20]
            for k in range(cnt):
                self.parent[nested[start + k]] = ti

    def s(self, idx: int) -> str:
        o = self.h["stringOffset"] + idx
        return self.d[o:self.d.index(b"\0", o)].decode("utf-8", "replace")

    def type_name(self, ti: int) -> str:
        t = self.types[ti]
        name = self.s(t[0])
        if ti in self.parent:
            return self.type_name(self.parent[ti]) + "/" + name
        ns = self.s(t[1])
        return f"{ns}.{name}" if ns else name

    def image_methods(self, image_name: str):
        """Yield (key, rid) for every method of one image. key identifies the
        method across builds: type, name, parameter count and names."""
        img = next((i for i in self.images if self.s(i[0]) == image_name), None)
        if img is None:
            raise KeyError(image_name)
        type_start, type_count = img[2], img[3]
        for ti in range(type_start, type_start + type_count):
            t = self.types[ti]
            mstart, mcount = t[9], t[16]
            tname = self.type_name(ti)
            for mi in range(mstart, mstart + mcount):
                m = self.methods[mi]
                pnames = tuple(self.s(self.params[m[4] + k][0]) for k in range(m[10]))
                yield (tname, self.s(m[0]), m[10], pnames), m[6] & 0xFFFFFF


# ============================================================== game (Windows)
def game_method_pointers(img: X.Image, module: str, expected: int) -> list[int]:
    """Find Il2CppCodeGenModule{name, count, methodPointers} for `module`."""
    needle = module.encode() + b"\0"
    data = img.pe.data
    hits = []
    for s in img.pe.sections:
        if s["exec"]:
            continue
        raw = data[s["raw"]: s["raw"] + s["rsize"]]
        i = raw.find(needle)
        while i >= 0:
            hits.append(img.base + s["va"] + i)
            i = raw.find(needle, i + 1)
    for slot in sorted(img.relocs):
        try:
            if img.u64_at(slot) not in hits:
                continue
            count = struct.unpack("<I", img.read(slot + 8, 4))[0]
            ptrs = img.u64_at(slot + 16)
        except ValueError:
            continue
        if count == expected and (slot + 16) in img.relocs:
            raw = img.read(ptrs, 8 * count)
            return list(struct.unpack(f"<{count}Q", raw))
    raise RuntimeError(f"Il2CppCodeGenModule for {module} not found in the game")


def win_runtime_calls(prog: X.Program, va: int, text_lo: int, text_hi: int) -> list[int]:
    """Direct calls/tail-jumps from a game function into .text, in address order."""
    instrs, _, _ = prog.walk(va)
    out = []
    for a in sorted(instrs):
        ins = instrs[a]
        if ins.flow_control in (FC.CALL, FC.UNCONDITIONAL_BRANCH) and ins.op0_kind == K.NEAR_BRANCH64:
            t = ins.near_branch_target
            if text_lo <= t < text_hi:
                out.append(t)
    return out


def paired_destructors(prog: X.Program, m: dict[int, str], callers: dict[int, list[int]], ng, wg) -> dict[int, str]:
    """Destructors of scope objects whose constructor is bound. Game code builds
    such an object on its stack (il2cpp::vm::ScopedThreadAttacher in every
    reverse P/Invoke wrapper) and destroys it at the end: `lea rcx,[rsp+X]; call
    ctor` ... `lea rcx,[rsp+X]; call dtor`. The Windows destructor often has the
    runtime calls it makes inlined, so the call graph can't reach it, but the
    first call made on the same slot after the constructor, agreed on by every
    caller, is it. Bound to the native D2 (base object) destructor. The
    reverse P/Invoke wrappers are generated code at the start of .text, so
    callers come from both the il2cpp section and the .text call graph."""
    found: dict[int, str] = {}
    taken = set(m.values())
    for cva, csym in list(m.items()):
        mt = re.match(r"^(.*)C[12]E(v|.*)$", csym)
        if not mt:
            continue
        dsym = mt.group(1) + "D2Ev"
        if dsym not in ng.callees or dsym in taken:
            continue
        votes: collections.Counter = collections.Counter()
        fns = set(callers.get(cva, ())) | {f for f, cs in wg.callees.items() if cva in cs}
        for fva in sorted(fns):
            instrs, _, _ = prog.walk(fva)
            slot, pending = None, set()
            for a in sorted(instrs):
                ins = instrs[a]
                if ins.mnemonic == I.Mnemonic.LEA and ins.op0_register == I.Register.RCX \
                        and ins.memory_base == I.Register.RSP:
                    slot = ins.memory_displacement
                    continue
                if ins.flow_control == FC.CALL and ins.op0_kind == K.NEAR_BRANCH64:
                    t = ins.near_branch_target
                    if t == cva and slot is not None:
                        pending.add(slot)
                    elif slot in pending:
                        votes[t] += 1
                        pending.discard(slot)
                    slot = None
                elif ins.op0_kind == K.REGISTER and ins.op0_register in (I.Register.RCX, I.Register.ECX):
                    slot = None   # rcx overwritten
        if not votes:
            continue
        (t, k), *rest = votes.most_common()
        if k >= 3 and not rest and t not in m:
            found[t] = dsym
            taken.add(dsym)
            print(f"    destructor by constructor pairing: {t:#x} -> {dsym} ({k} callers agree)", flush=True)
    return found


# ============================================================== probe (native)
GENERATED = re.compile(r"_m[0-9A-F]{40}(_gshared)?$|_t[0-9A-F]{40}|^_?U3C|_AdjustorThunk$")


def probe_method_names(codegen_c: Path) -> list[str | None]:
    text = codegen_c.read_text(encoding="utf-8-sig", errors="replace")
    m = re.search(r"static Il2CppMethodPointer s_methodPointers\[(\d+)\]\s*=\s*\{(.*?)\};", text, re.S)
    if not m:
        raise RuntimeError(f"s_methodPointers not found in {codegen_c}")
    names = [n.strip() for n in m.group(2).split(",") if n.strip()]
    if len(names) != int(m.group(1)):
        raise RuntimeError("s_methodPointers count mismatch")
    return [None if n == "NULL" else n for n in names]


def native_stubs(objdump: str, dylib: Path) -> dict[int, str]:
    """Address of each __stubs entry -> imported symbol name."""
    r = subprocess.run([objdump, "--macho", "--indirect-symbols", str(dylib)],
                       capture_output=True, text=True, check=True)
    out, in_stubs = {}, False
    for line in r.stdout.splitlines():
        if line.startswith("Indirect symbols for"):
            in_stubs = "(__TEXT,__stubs)" in line
            continue
        parts = line.split()
        if in_stubs and len(parts) == 3 and parts[0].startswith("0x"):
            out[int(parts[0], 16)] = parts[2]
    return out


def native_calls(dylib: Path, wanted: set[str]) -> dict[str, list[str]]:
    """symbol -> callees (bl / b to another function), in address order.
    Calls through __stubs are named after the imported symbol."""
    objdump = subprocess.run(["xcrun", "-f", "llvm-objdump"], capture_output=True, text=True).stdout.strip()
    stubs = native_stubs(objdump, dylib)
    proc = subprocess.Popen([objdump, "-d", "--no-show-raw-insn", str(dylib)], stdout=subprocess.PIPE,
                            text=True, errors="replace")
    head = re.compile(r"^[0-9a-f]+ <(.+)>:$")
    call = re.compile(r"\t(bl|b)\t0x([0-9a-f]+) <([^>]+)>$")
    out, cur = {}, None
    for line in proc.stdout:  # type: ignore[union-attr]
        if line[:1] in "0123456789abcdef" and line.rstrip().endswith(">:"):
            m = head.match(line.rstrip())
            cur = m.group(1) if m and m.group(1) in wanted else None
            if cur is not None:
                out[cur] = []
            continue
        if cur is None:
            continue
        m = call.search(line.rstrip())
        if not m:
            continue
        target = int(m.group(2), 16)
        if target in stubs:
            out[cur].append(stubs[target])
        elif "+" not in m.group(3) and m.group(3) != cur:
            out[cur].append(m.group(3))
    proc.wait()
    return out


def demangle(names: list[str]) -> dict[str, str]:
    r = subprocess.run(["c++filt", "-_"], input="\n".join(names), capture_output=True, text=True)
    return dict(zip(names, r.stdout.splitlines()))


# =================================================================== matching
def lcs_align(a: list, b: list):
    """Index pairs of a longest common subsequence of a and b."""
    n, m = len(a), len(b)
    if n * m > 40000:
        return []
    L = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            L[i][j] = L[i + 1][j + 1] + 1 if a[i] == b[j] and a[i] is not None else max(L[i + 1][j], L[i][j + 1])
    i = j = 0
    out = []
    while i < n and j < m:
        if a[i] == b[j] and a[i] is not None:
            out.append((i, j)); i += 1; j += 1
        elif L[i + 1][j] >= L[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def decide(votes: dict[int, collections.Counter], min_votes=3, min_share=0.6) -> dict[int, tuple[str, int, float]]:
    import runtime_graph as RG
    out = {}
    for w, c in votes.items():
        tot = sum(c.values())
        sym, n = c.most_common(1)[0]
        if RG.NEVER_BIND.match(sym):
            continue
        if n >= min_votes and n / tot >= min_share:
            out[w] = (sym, n, n / tot)
    return out


def list_common(aot: Path, engine: Path) -> int:
    """Print the game's assemblies that also ship with Unity (one per line)."""
    work = Path(load_env(REPO / ".work.conf")["SYBERIA_WORK"])
    g = Metadata(work / "game/SyberiaHD_Data/il2cpp_data/Metadata/global-metadata.dat")
    have = {p.name for d in (aot, aot / "Facades", engine) for p in d.glob("*.dll")}
    for i in g.images:
        name = g.s(i[0])
        if name in have:
            print(name)
    return 0


def initial_q(img, va: int) -> int:
    """The 8 bytes at va in the file image (0 past a section's raw data)."""
    rva = va - img.base
    for sec in img.pe.sections:
        if sec["va"] <= rva < sec["va"] + max(sec["vsize"], sec["rsize"]):
            off = rva - sec["va"]
            return struct.unpack_from("<Q", img.pe.data, sec["raw"] + off)[0] if off + 8 <= sec["rsize"] else 0
    return 0


def generated_code_end(img, prog, wg, lo: int, hi: int) -> int:
    """End of the generated code at the start of .text: MSVC puts the COMDAT
    copies of generated methods there, before the runtime's objects. The last
    method pointer of the code registration in .text marks it."""
    import codereg
    reg = codereg.find(img.pe)
    fps = [f for f in codereg.function_pointers(img.pe, reg) if lo <= f < hi] if reg else []
    if not fps:
        return 0
    end = max(fps)
    return prog.bounds.get(end) or end + 1


def proven_anchors(work: Path, ng) -> dict[int, str]:
    """{Windows VA: native symbol} from the exported API's jumps and the
    internal calls' method pointers (recomp/api_bind.py, recomp/icall_bind.py)."""
    import api_bind
    import bridge
    from analyze import PE
    pe = PE(work / "game" / "GameAssembly.dll")
    env = load_env(work / "unity.env")
    ext, _ = bridge.runtime_symbols(work)
    out: dict[int, str] = {}
    ng.export_targets = set()
    api, _ = api_bind.bindings(pe, Path(env["LIBIL2CPP"]) / "il2cpp-api-functions.h", ext)
    for va, e in api.items():
        nc = ng.callees.get(e["symbol"], [])
        if e["name"].endswith("(jump target)") and len(nc) == 1:
            out[va] = nc[0]
            ng.export_targets.add(nc[0])
    dump = work / "bind" / "icalls.jsonl"
    if dump.exists():
        import codereg
        import icall_bind
        reg = codereg.find(pe)
        ic, _ = icall_bind.bindings(pe, reg, dump.read_text().splitlines(), ext, set())
        for va, e in ic.items():
            if e["symbol"] in ng.callees and va not in out:
                out[va] = e["symbol"]
    return out



# Libraries whose C structs differ between Windows and macOS: zlib's z_stream
# holds `unsigned long` fields, 4 bytes on Windows (LLP64) and 8 on macOS
# (LP64), so a native inflate() reads a Windows z_stream's pointers from the
# wrong offsets. Their translated copies keep running on their own structs,
# like libc++'s std:: in runtime_graph.NEVER_BIND. brotli goes with it: the
# same .NET compression code drives both.
FOREIGN_LAYOUT_SOURCES = re.compile(r"/external/zlib/|/ClassLibraryPAL/brotli/")


def foreign_layout_symbols(dylib: Path) -> set[str]:
    """The functions the probe build compiled from FOREIGN_LAYOUT_SOURCES,
    as Mach-O symbol names, read from the compile units in its dSYM."""
    dsym = Path(str(dylib) + ".dSYM")
    if not dsym.exists():
        sys.exit(f"bind_runtime: no debug info at {dsym}; it names the zlib and brotli functions to keep translated")
    out = subprocess.run(["xcrun", "llvm-dwarfdump", "--debug-info", "--recurse-depth=1", str(dsym)],
                         capture_output=True, text=True, check=True).stdout
    syms: set[str] = set()
    foreign = False
    die: dict | None = None     # the DIE being read: its tag and attributes

    def close(d):
        # a function defined in the unit, not the declaration of one it calls
        if d and foreign and d["tag"] == "DW_TAG_subprogram" and not d.get("DW_AT_declaration"):
            name = d.get("DW_AT_linkage_name") or d.get("DW_AT_name")
            if name:
                syms.add("_" + name)

    for line in out.splitlines():
        t = re.search(r"\b(DW_TAG_\w+)", line)
        if t:
            close(die)
            die = {"tag": t.group(1)}
            continue
        at = re.search(r"\b(DW_AT_\w+)\s+\((.*)\)\s*$", line)
        if not at or die is None:
            continue
        val = at.group(2).strip('"')
        die[at.group(1)] = val
        if die["tag"] == "DW_TAG_compile_unit" and at.group(1) == "DW_AT_name":
            foreign = bool(FOREIGN_LAYOUT_SOURCES.search(val))
    close(die)
    return syms


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--list-common":
        return list_common(Path(sys.argv[2]), Path(sys.argv[3]))
    t0 = time.time()
    work = Path(load_env(REPO / ".work.conf")["SYBERIA_WORK"])
    probe = work / "il2cpp-match"
    if not (probe / "GameAssembly.dylib").exists():
        probe = work / "libil2cpp"
    print(f"    probe build: {probe}", flush=True)
    out_dir = work / "bind"
    if "--out" in sys.argv:     # somewhere else (comparing runs)
        out_dir = Path(sys.argv[sys.argv.index("--out") + 1])
    out_dir.mkdir(parents=True, exist_ok=True)

    print("==> metadata", flush=True)
    gmeta = Metadata(work / "game/SyberiaHD_Data/il2cpp_data/Metadata/global-metadata.dat")
    pmeta = Metadata(probe / "data/Metadata/global-metadata.dat")
    g_images = {gmeta.s(i[0]) for i in gmeta.images}
    p_images = {pmeta.s(i[0]) for i in pmeta.images}
    shared = sorted(g_images & p_images, key=lambda n: (n != "mscorlib.dll", n))

    print("==> game binary", flush=True)
    img = X.Image(work / "game/GameAssembly.dll")
    prog = X.Program(img, ["il2cpp"], [])
    # a function's calls include the chained chunks it falls through into: the
    # call sequences the neighbourhood pass compares are whole functions
    prog.walk_through_chunks = True
    prog.discover()
    text = next(s for s in img.exec if s["name"] == ".text")
    lo, hi = img.base + text["va"], img.base + text["va"] + text["vsize"]

    print(f"==> pairing methods across {len(shared)} shared assemblies", flush=True)
    pairs = []   # (game VA, native symbol)
    for image in shared:
        cg = probe / "gen" / (image[:-4] + "_CodeGen.c")
        if not cg.exists():
            continue
        g_list = list(gmeta.image_methods(image))
        p_list = list(pmeta.image_methods(image))
        dup = {k for k, n in collections.Counter(k for k, _ in g_list).items() if n > 1}
        dup |= {k for k, n in collections.Counter(k for k, _ in p_list).items() if n > 1}
        gm = {k: r for k, r in g_list if k not in dup}
        pm = {k: r for k, r in p_list if k not in dup}
        if not gm:
            continue
        try:
            g_ptrs = game_method_pointers(img, image, max(r for _, r in g_list))
        except RuntimeError:
            continue
        p_names = probe_method_names(cg)
        before = len(pairs)
        for key, grid in gm.items():
            if key not in pm:
                continue
            gva = g_ptrs[grid - 1] if grid - 1 < len(g_ptrs) else 0
            pname = p_names[pm[key] - 1] if pm[key] - 1 < len(p_names) else None
            if gva and pname:
                pairs.append((gva, "_" + pname))
        if len(pairs) - before:
            print(f"    {image}: {len(pairs) - before:,} pairs", flush=True)
    print(f"    method pairs: {len(pairs):,}", flush=True)
    ncalls = native_calls(probe / "GameAssembly.dylib", {p for _, p in pairs})
    print(f"    native functions read: {len(ncalls):,} ({time.time() - t0:.0f}s)", flush=True)

    seqs = []
    for gva, psym in pairs:
        if psym not in ncalls:
            continue
        w = win_runtime_calls(prog, gva, lo, hi)
        n = [c for c in ncalls[psym] if not GENERATED.search(c)]
        if w or n:
            seqs.append((w, n))
    print(f"    pairs with runtime calls: {len(seqs):,}", flush=True)

    # round 1: equal-length sequences vote position by position
    votes: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    for w, n in seqs:
        if len(w) == len(n):
            for a, b in zip(w, n):
                votes[a][b] += 1
    decided = decide(votes)
    print(f"==> round 1: {len(decided):,} runtime functions named", flush=True)

    # rounds 2+: align with known names, vote single-gap positions between anchors
    for rnd in range(2, 6):
        votes2: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
        for w, n in seqs:
            if len(w) == len(n):
                for a, b in zip(w, n):
                    votes2[a][b] += 1
                continue
            mapped = [decided[a][0] if a in decided else None for a in w]
            al = lcs_align(mapped, n)
            anchors = [(-1, -1)] + al + [(len(w), len(n))]
            for (i0, j0), (i1, j1) in zip(anchors, anchors[1:]):
                gw, gn = list(range(i0 + 1, i1)), list(range(j0 + 1, j1))
                if gw and len(gw) == len(gn):
                    for a, b in zip(gw, gn):
                        votes2[w[a]][n[b]] += 1
            for i, j in al:
                votes2[w[i]][n[j]] += 1
        new = decide(votes2)
        gained = len(new) - len(decided)
        decided = new
        print(f"==> round {rnd}: {len(decided):,} named ({gained:+,})", flush=True)
        if gained <= 0:
            break
        votes = votes2

    # order-independent round: clang and MSVC lay out cold paths (throws)
    # differently, so positions drift. A pair votes "w is s" when w occurs
    # as often in the Windows function as s does in the native one, among
    # the callees that are still unexplained on both sides.
    for rnd in range(1, 4):
        named_syms = {v[0] for v in decided.values()}
        co: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
        seen = collections.Counter()
        for w, n in seqs:
            cw = collections.Counter(a for a in w if a not in decided)
            cn = collections.Counter(b for b in n if b not in named_syms)
            for a, ca in cw.items():
                seen[a] += 1
                for b, cb in cn.items():
                    if ca == cb:
                        co[a][b] += 1
        added = 0
        for a, c in co.items():
            b, k = c.most_common(1)[0]
            second = c.most_common(2)[1][1] if len(c) > 1 else 0
            if k >= 4 and k / seen[a] >= 0.75 and k >= 2 * second:
                decided[a] = (b, k, k / seen[a]); added += 1
        print(f"==> unordered round {rnd}: {len(decided):,} named ({added:+,})", flush=True)
        if not added:
            break

    # presence round: clang merges a function's noreturn throws into one call
    # and drops bounds checks it can prove, so counts differ. Pair w and s
    # when they occur in (almost) the same set of method pairs.
    named_syms = {v[0] for v in decided.values()}
    pres_w, pres_s = collections.Counter(), collections.Counter()
    both: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    for w, n in seqs:
        sw = {a for a in w if a not in decided}
        sn = {b for b in n if b not in named_syms}
        pres_w.update(sw); pres_s.update(sn)
        for a in sw:
            for b in sn:
                both[a][b] += 1
    added = 0
    for a, c in both.items():
        scored = sorted(((k / (pres_w[a] + pres_s[b] - k), k, b) for b, k in c.items()), reverse=True)
        j, k, b = scored[0]
        j2 = scored[1][0] if len(scored) > 1 else 0.0
        if k >= 5 and j >= 0.5 and j2 < 0.6 * j:
            decided[a] = (b, k, j); added += 1
    print(f"==> presence round: {len(decided):,} named ({added:+,})", flush=True)

    # ---- phase 2: the runtime's own call graph -----------------------------
    import runtime_graph as RG
    decided = {w: v for w, v in decided.items() if not RG.NEVER_BIND.match(v[0])}
    print("==> runtime call graphs", flush=True)
    ng = RG.NativeGraph(probe / "GameAssembly.dylib")
    site_count = collections.Counter()
    callers: dict[int, list[int]] = collections.defaultdict(list)   # .text target -> game functions calling it
    for va in sorted(prog.seeds):
        if img.sec_of(va)["name"] == "il2cpp":
            calls = win_runtime_calls(prog, va, lo, hi)
            site_count.update(calls)
            for t in set(calls):
                callers[t].append(va)
    exports_by_va = {img.base + r: n for n, r in prog.exports()}
    # exports are roots too: an export stub without unwind info that game code
    # doesn't call would otherwise never be read, nor the jump it makes
    wg = RG.WinGraph(prog, lo, hi, set(site_count) | {va for va in exports_by_va if lo <= va < hi})
    print(f"    native runtime functions: {len(ng.callees):,}  windows .text functions: {len(wg.callees):,} "
          f"({time.time() - t0:.0f}s)", flush=True)
    dmn = demangle(sorted(k.split("@")[0] for k in ng.callees))
    dmn = {k: dmn.get(k.split("@")[0], k) for k in ng.callees}
    source: dict[int, str] = {}
    m: dict[int, str] = {}
    for va, name in exports_by_va.items():
        if "_" + name in ng.callees and lo <= va < hi:
            m[va] = "_" + name; source[va] = "export"
    # bindings with proof (see bridge.py): what an export jumps to is the
    # native export's own tail callee; an internal call's body is the runtime
    # function of the same name
    for va, sym in proven_anchors(work, ng).items():
        if va not in m:
            m[va] = sym; source[va] = "export-target" if sym in ng.export_targets else "icall"
    taken = set(m.values())
    strs = RG.unique_string_anchors(wg, ng)
    for va, sym in strs.items():
        if va not in m and sym not in taken:
            m[va] = sym; source[va] = "string"; taken.add(sym)
    strong = 0
    for va, (sym, k, share) in sorted(decided.items(), key=lambda kv: -kv[1][1]):
        if RG.signature_conflict(va, dmn.get(sym, ""), wg):
            continue
        if k >= 20 and share >= 0.9 and va not in m and sym not in taken and \
                (sym in ng.callees or sym in ng.imports):
            m[va] = sym; source[va] = "game-votes"; taken.add(sym); strong += 1
    keep = set(m)   # exports, proven anchors, unique strings, strong votes: not second-guessed
    print(f"    strong game-code votes used as anchors: {strong}", flush=True)
    log = lambda t: print(t, flush=True)  # noqa: E731
    print(f"    anchors: {len(keep)} ({sum(1 for v in source.values() if v == 'export')} exports, "
          f"{sum(1 for v in source.values() if v == 'string')} unique strings)", flush=True)
    m = RG.propagate(m, wg, ng, log=log)
    m, dropped = RG.validate(m, wg, ng, keep, dmn)
    # then the game-code votes, checked against what the graph already knows
    taken = set(m.values())
    nv = 0
    for va, (sym, _, _) in sorted(decided.items(), key=lambda kv: -kv[1][1]):
        if va not in m and sym not in taken and (sym in ng.callees or sym in ng.imports):
            m[va] = sym; source[va] = "game-votes"; taken.add(sym); nv += 1
    m, d2 = RG.validate(m, wg, ng, keep, dmn)
    dropped += d2
    print(f"    game-code votes added: {nv}, rejected by validation: {len(d2)}", flush=True)
    m = RG.propagate(m, wg, ng, log=log)
    for va in m:
        source.setdefault(va, "call-graph")
    m, d3 = RG.validate(m, wg, ng, keep, dmn)
    dropped += d3
    # islands that positional alignment can't reach, then propagation again
    for _ in range(4):
        before = len(m)
        m = RG.neighborhood(m, wg, ng, log=log)
        m, d4 = RG.validate(m, wg, ng, keep, dmn)
        m = RG.propagate(m, wg, ng, log=log)
        m, d5 = RG.validate(m, wg, ng, keep, dmn)
        dropped += d4 + d5
        for va in m:
            source.setdefault(va, "neighbourhood")
        if len(m) <= before:
            break
    foreign = foreign_layout_symbols(probe / "GameAssembly.dylib")
    kept_translated = sorted(sym for sym in m.values() if sym in foreign)
    m = {va: sym for va, sym in m.items() if not RG.NEVER_BIND.match(sym) and sym not in foreign}
    print(f"    kept translated (Windows struct layout): {len(kept_translated)} zlib/brotli functions "
          f"of {len(foreign)}", flush=True)
    for va, sym in paired_destructors(prog, m, callers, ng, wg).items():
        m[va] = sym; source[va] = "ctor-pair"
    # anchors skip validation; only proven ones may sit off a function start
    inside = [va for va in m if (va in wg.fragments or (va % 16 and va not in wg.real) or wg.inside(va))
              and source.get(va) not in ("export", "export-target", "icall")]
    for va in inside:
        dropped.append({"va": f"{va:#x}", "symbol": m.pop(va), "agree": -4, "checked": -4})
    print(f"    validation: {len(m):,} kept, {len(d3)} dropped", flush=True)
    agree_tot = chk_tot = 0
    for va, sym in m.items():
        a, c = RG.consistency(va, sym, m, wg, ng)
        agree_tot += a; chk_tot += c
    ev = RG.evidence(m, source, wg, ng, dmn)
    print(f"    independent checks: shared strings in {ev['string_overlap']}/{ev['string_pairs']} pairs "
          f"that have strings on both sides; argument widths consistent in "
          f"{ev['argwidth_consistent']}/{ev['argwidth_pairs']} pairs", flush=True)
    print(f"    callee agreement over kept pairs: {agree_tot:,}/{chk_tot:,} "
          f"({100.0 * agree_tot / max(1, chk_tot):.1f}%)", flush=True)
    decided = {va: (sym, decided[va][1] if va in decided and decided[va][0] == sym else 0,
                    decided[va][2] if va in decided and decided[va][0] == sym else 0.0)
               for va, sym in m.items()}

    # coverage against everything the game code calls in .text
    print("==> coverage over all game code", flush=True)
    total_sites = sum(site_count.values())
    named_sites = sum(c for t, c in site_count.items() if t in decided)
    gsec = next(x for x in img.exec if x["name"] == "il2cpp")
    gen_end = generated_code_end(img, prog, wg, lo, hi)
    const = RG.constant_globals(wg, lambda a: initial_q(img, a))
    host = set(ehinfo.find_cxx_throw(img.pe, img.base))     # replaced by host code in the translator
    crt = work / "bind" / "crt_map.json"                           # C runtime math, named by behavior (crt_bind.py)
    if crt.exists():
        host |= {int(va, 16) for va in json.loads(crt.read_text())["named"]}
    print(f"    generated code in .text up to {gen_end:#x}; {len(const)} constant globals "
          f"(CPU feature flags, stack cookie)", flush=True)
    kinds = RG.classify(wg, set(decided) | host, img.base + gsec["va"], img.base + gsec["va"] + gsec["vsize"],
                        const, gen_end)
    by_kind = collections.Counter()
    fn_kind = collections.Counter()
    roots = collections.Counter()
    for t, c in site_count.items():
        k = kinds.get(t, "unsafe")
        by_kind[k] += c
        fn_kind[k] += 1
        if k == "unsafe":
            roots[RG.classify.root.get(t, t)] += c
    exports = {img.base + r: n for n, r in prog.exports()}
    dm = demangle(sorted({s for s, _, _ in decided.values()}))

    result = {
        "runtime_targets": len(site_count), "call_sites": total_sites,
        "generated_code_end": f"{gen_end:#x}",
        "named_targets": sum(1 for t in site_count if t in decided), "named_sites": named_sites,
        "matched_runtime_functions": len(decided),
        "evidence": ev,
        "callee_agreement": [agree_tot, chk_tot],
        "map": {f"{w:#x}": {"symbol": s, "demangled": dm.get(s, s), "source": source.get(w),
                             "votes": n, "share": round(sh, 3),
                             "call_sites": site_count.get(w, 0), "export": exports.get(w)}
                for w, (s, n, sh) in sorted(decided.items())},
        "dropped_by_validation": dropped,
        "targets_by_kind": {k: {"functions": fn_kind[k], "call_sites": by_kind[k]} for k in fn_kind},
        "unsafe_roots": [{"va": f"{rt:#x}", "call_sites": c, "imports": sorted(wg.imports.get(rt, ())),
                          "globals": wg.globals_rw.get(rt, 0), "tls": rt in wg.tls, "size": wg.size.get(rt, 0)}
                         for rt, c in roots.most_common()],
        "unsafe_targets": [{"va": f"{t:#x}", "call_sites": c, "root": f"{RG.classify.root.get(t, t):#x}"}
                           for t, c in site_count.most_common() if kinds.get(t, "unsafe") == "unsafe"],
        "unnamed_top": [{"va": f"{t:#x}", "call_sites": c, "export": exports.get(t),
                         "generated": t < gen_end,
                         "kind": kinds.get(t, "unsafe"),
                         "imports": sorted(wg.imports.get(t, ())), "globals": wg.globals_rw.get(t, 0),
                         "size": wg.size.get(t, 0)}
                        for t, c in site_count.most_common() if t not in decided],
    }
    (out_dir / "runtime_map.json").write_text(json.dumps(result, indent=1))
    print(f"    runtime functions called by game code: {len(site_count):,}, call sites: {total_sites:,}")
    print(f"    named: {result['named_targets']:,} functions = "
          f"{100.0 * named_sites / max(1, total_sites):.2f}% of call sites")
    print("    by how game code may call them:")
    for k in ("bound", "pure", "indirect", "unsafe"):
        print(f"      {k:<9} {fn_kind[k]:>5,} functions  {by_kind[k]:>8,} call sites "
              f"({100.0 * by_kind[k] / max(1, total_sites):.2f}%)")
    print("    most-called, with names:")
    for t, c in site_count.most_common(15):
        if t in decided:
            s, n, sh = decided[t]
            print(f"      {t:#x} {c:>7,}  {dm.get(s, s)[:90]}  [{source.get(t)}]")
        else:
            print(f"      {t:#x} {c:>7,}  ?  {exports.get(t) or ''}")
    print(f"    written: {out_dir / 'runtime_map.json'} ({time.time() - t0:.0f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
