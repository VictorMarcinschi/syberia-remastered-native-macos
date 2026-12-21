"""Convert a Unity 2022.3 Shader's D3D11 programs to Metal.

The game ships its shaders for D3D11 only (shader compiler platform 4); the
Mac player loads platform 14 (Metal), whose programs are Metal Shading
Language source that the player compiles at load time. For each program:

  1. give the stripped DXBC an RDEF chunk built from Unity's parameter table
     (dxbc.with_rdef), so HLSLcc, the cross-compiler Unity itself uses, can
     read it;
  2. translate it with HLSLcc (hlslcc_tool, built by build_hlslcc.sh);
  3. rewrite the constant buffer structs HLSLcc packs Metal style so every
     member sits at its D3D11 offset: Unity fills some buffers with fixed
     layouts (UnityPerDraw, UnityPerFrame...) and HDRP uploads whole C#
     structs laid out like HLSL cbuffers, so the D3D11 layout is the one the
     data has;
  4. use Unity's Metal conventions where HLSLcc's public version differs
     (render pass output remapping through function constant 1, invariant
     vertex positions), and write Unity's Metal program and parameter
     entries.

convert_shader() does this for a whole Shader type tree; convert_assets.py
runs it over the game's data files. Our code; no game data.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import lz4.block

import dxbc
import unity_blob as ub

HLSLCC_FLAG_TRANSLATE_MATRICES = 0x20000
FLAGS = HLSLCC_FLAG_TRANSLATE_MATRICES

STAGES = ("progVertex", "progFragment", "progGeometry", "progHull", "progDomain", "progRayTracing")
SEGMENT_LIMIT = 8 << 20     # Unity starts a new blob segment before 8 MiB


class ConvertError(Exception):
    pass


# ---- running HLSLcc ---------------------------------------------------------------

class Translator:
    """Runs hlslcc_tool over many programs, in parallel, caching by content."""

    def __init__(self, tool: str, flags: int = FLAGS, workers: int = 0):
        self.tool, self.flags = tool, flags
        self.workers = workers or os.cpu_count() or 4
        self.cache: dict = {}

    def _run_chunk(self, blobs: list) -> list:
        out = [None] * len(blobs)
        start = 0
        while start < len(blobs):
            data = b"".join(struct.pack("<I", len(b)) + b for b in blobs[start:])
            p = subprocess.run([self.tool, "-b", "-f", str(self.flags)], input=data, capture_output=True)
            got = 0
            for line in p.stdout.splitlines():
                j = json.loads(line)
                out[start + int(j["file"])] = j
                got += 1
            if got == len(blobs) - start:
                break
            # the program after the last one reported brought HLSLcc down
            out[start + got] = {"ok": False, "error": f"hlslcc crashed (status {p.returncode})", "events": []}
            start += got + 1
        return out

    def run(self, blobs: list) -> list:
        keys = [hashlib.sha1(b).digest() for b in blobs]
        todo = {}
        for k, b in zip(keys, blobs):
            if k not in self.cache and k not in todo:
                todo[k] = b
        if todo:
            items = list(todo.items())
            n = max(1, min(self.workers, len(items) // 16 or 1))
            chunks = [items[i::n] for i in range(n)]
            with ThreadPoolExecutor(n) as ex:
                for chunk, res in zip(chunks, ex.map(lambda c: self._run_chunk([b for _, b in c]), chunks)):
                    for (k, _), r in zip(chunk, res):
                        self.cache[k] = r
        return [self.cache[k] for k in keys]

    def _run_chains(self, chains: list) -> list:
        out = [None] * len(chains)
        start = 0
        while start < len(chains):
            data = b"".join(struct.pack("<I", len(c)) + b"".join(struct.pack("<I", len(b)) + b for b in c)
                            for c in chains[start:])
            p = subprocess.run([self.tool, "-c", "-f", str(self.flags)], input=data, capture_output=True)
            got = 0
            for line in p.stdout.splitlines():
                j = json.loads(line)
                out[start + int(j["file"])] = j
                got += 1
            if got == len(chains) - start:
                break
            out[start + got] = {"ok": False, "stages": [], "error": f"hlslcc crashed (status {p.returncode})"}
            start += got + 1
        return out

    def run_chains(self, chains: list) -> list:
        """Tessellation chains (vertex, hull, domain DXBC) -> hlslcc_tool -c results."""
        keys = [hashlib.sha1(b"chain" + b"".join(struct.pack("<I", len(b)) + b for b in c)).digest() for c in chains]
        todo = {}
        for k, c in zip(keys, chains):
            if k not in self.cache and k not in todo:
                todo[k] = c
        if todo:
            items = list(todo.items())
            n = max(1, min(self.workers, len(items) // 4 or 1))
            parts = [items[i::n] for i in range(n)]
            with ThreadPoolExecutor(n) as ex:
                for part, res in zip(parts, ex.map(lambda c: self._run_chains([b for _, b in c]), parts)):
                    for (k, _), r in zip(part, res):
                        self.cache[k] = r
        return [self.cache[k] for k in keys]


# ---- constant buffer layout -------------------------------------------------------

_SCALAR = {"float": 4, "int": 4, "uint": 4, "bool": 1, "half": 2, "short": 2, "ushort": 2, "uchar": 1, "char": 1}
_DECL = re.compile(r"^(\s*)((?:packed_)?[A-Za-z_]\w*)\s+([A-Za-z_]\w*)\s*(?:\[(\d+)\])?\s*;\s*$")
_VEC = re.compile(r"^(packed_)?(float|half|int|uint|short|ushort|bool|uchar|char)([234])?$")


def _struct_span(src: str, name: str):
    """(start, end) of the body of `struct name { ... };` in src, or None."""
    m = re.search(r"\bstruct\s+" + re.escape(name) + r"\s*\{\n", src)
    if not m:
        return None
    end = src.index("\n};", m.end())
    return m.end(), end


class Layout:
    """Rewrites HLSLcc's constant buffer structs to D3D11 offsets."""

    def __init__(self, src: str):
        self.src = src
        self.struct_info: dict = {}     # type name -> (size, align)
        self.widened: list = []         # (cb instance name, member, components)

    def _type_info(self, tname: str):
        m = _VEC.match(tname)
        if m:
            packed, base, n = m.group(1), m.group(2), int(m.group(3) or 1)
            b = _SCALAR[base]
            if packed or n == 1:
                return b * n, b, base, n
            size = b * (4 if n == 3 else n)
            return size, size, base, n
        if tname in self.struct_info:
            size, align = self.struct_info[tname]
            return size, align, None, 0
        raise ConvertError(f"unknown member type {tname}")

    def rebuild(self, type_name: str, entries: list, total: int | None, instance: str | None):
        """Lay out struct `type_name`: entries are (d3d offset, name, Member|Struct)
        in declaration order; `total` pads the struct to that size (array
        element stride); `instance` is the variable the code reads it through,
        for widened arrays."""
        span = _struct_span(self.src, type_name)
        if span is None:
            raise ConvertError(f"struct {type_name} not found")
        a, b = span
        lines = [l for l in self.src[a:b].split("\n") if l.strip()]
        if len(lines) != len(entries):
            raise ConvertError(f"{type_name}: {len(lines)} members declared, {len(entries)} expected")
        # nested struct types first (their sizes decide ours)
        for (off, name, obj), line in zip(entries, lines):
            if isinstance(obj, ub.Struct):
                m = _DECL.match(line)
                stride = (obj.struct_size + 15) & ~15
                self.rebuild(m.group(2), [(mm.offset, mm.name, mm) for mm in sorted(obj.members, key=lambda x: x.offset)],
                             stride, None)
        span = _struct_span(self.src, type_name)
        a, b = span
        lines = [l for l in self.src[a:b].split("\n") if l.strip()]
        out, cur, align_max, pads = [], 0, 4, 0
        indent = "    "
        for k, ((off, name, obj), line) in enumerate(zip(entries, lines)):
            m = _DECL.match(line)
            if not m:
                raise ConvertError(f"{type_name}: cannot read member line {line.strip()!r}")
            indent, tname, vname, count = m.group(1), m.group(2), m.group(3), int(m.group(4) or 0)
            nxt = entries[k + 1][0] if k + 1 < len(entries) else (total if total is not None else None)
            if off < cur:
                raise ConvertError(f"{type_name}.{vname}: D3D offset {off} below Metal offset {cur}")
            if off > cur:
                out.append(f"{indent}uchar _rc_pad{pads}[{off - cur}];")
                pads += 1
                cur = off
            size, align, base, n = self._type_info(tname)
            if base is not None and count > 1 and n in (1, 2) and not tname.startswith("packed_"):
                # D3D11 puts each array element in its own 16-byte register
                tname = f"{base}4"
                size, align = 16, 16
                self.widened.append((instance, vname, n))
            elif base is not None and n >= 2:
                span_end = off + size * max(count, 1)
                if off % align or (nxt is not None and span_end > nxt):
                    if count > 1 and n == 3:
                        # only the last element's spare lane is shared
                        if off % 16 or (nxt is not None and off + 16 * (count - 1) + 12 > nxt):
                            raise ConvertError(f"{type_name}.{vname}: float3 array layout")
                    else:
                        tname = f"packed_{base}{n}"
                        size, align = _SCALAR[base] * n, _SCALAR[base]
            elif base is None and off % align:
                raise ConvertError(f"{type_name}.{vname}: struct member at {off} not aligned to {align}")
            out.append(f"{indent}{tname} {vname}" + (f"[{count}]" if count else "") + ";")
            cur += size * max(count, 1)
            align_max = max(align_max, align)
        if total is not None:
            if cur > total:
                raise ConvertError(f"{type_name}: {cur} bytes, stride {total}")
            if cur < total:
                out.append(f"{indent}uchar _rc_pad{pads}[{total - cur}];")
                cur = total
            if total % align_max:
                raise ConvertError(f"{type_name}: stride {total} not a multiple of alignment {align_max}")
        size = (cur + align_max - 1) // align_max * align_max
        self.struct_info[type_name] = (size, align_max)
        self.src = self.src[:a] + "\n".join(out) + self.src[b:]

    def patch_widened(self):
        for inst, member, n in self.widened:
            if inst is None:
                raise ConvertError(f"widened array {member} inside a nested struct")
            pat = re.compile(r"\b" + re.escape(inst) + r"\." + re.escape(member) + r"\[")
            pos, out = 0, []
            for m in pat.finditer(self.src):
                if m.start() < pos:
                    continue
                depth, i = 1, m.end()
                while depth:
                    c = self.src[i]
                    depth += (c == "[") - (c == "]")
                    i += 1
                out.append(self.src[pos:i])
                out.append(".x" if n == 1 else ".xy")
                pos = i
            out.append(self.src[pos:])
            self.src = "".join(out)


def cb_metal_name(name: str, stage: str) -> str:
    """HLSLcc's name for a constant buffer (ToMetal::GetCBName)."""
    if name.startswith("$"):
        return name[1:] if stage == "cs" else ("V" if stage == "vs" else "F") + name[1:]
    return name


# ---- Unity's Metal conventions ------------------------------------------------------

_REMAP_DECL = ("#ifndef XLT_REMAP_O\n\t#define XLT_REMAP_O {0, 1, 2, 3, 4, 5, 6, 7}\n#endif\n"
               "constexpr constant uint xlt_remap_o[] = XLT_REMAP_O;\n")


# HDRP reads the stencil buffer through _StencilTexture (a uint2 view of the
# depth-stencil target) with Core RP's GetStencilValue, which takes .y on D3D11
# (the G8 of X24_G8_UINT) and .x everywhere else: a Metal stencil view returns
# the stencil value in its first channel. Programs translated from D3D11 read
# .y, which is 0 on Metal, so HDRP would see no pixel marked for deferred
# lighting (and SSR, TAA, decals... their stencil bits). The first channel of
# the D3D view is never read, so every y in a _StencilTexture read becomes x.
STENCIL_TEXTURES = ("_StencilTexture",)


def stencil_from_first_channel(src: str) -> str:
    for name in STENCIL_TEXTURES:
        out, pos = [], 0
        needle = name + ".read("
        while True:
            i = src.find(needle, pos)
            if i < 0:
                break
            j, depth = i + len(needle), 1
            while depth and j < len(src):
                depth += {"(": 1, ")": -1}.get(src[j], 0)
                j += 1
            m = re.match(r"\.([xyzw]+)", src[j:])
            out.append(src[pos:j])
            if m:
                out.append("." + m.group(1).replace("y", "x"))
                j += m.end()
            pos = j
        out.append(src[pos:])
        src = "".join(out)
    return src


def unity_conventions(src: str, stage: str) -> str:
    src = stencil_from_first_channel(src)
    if stage == "ps" and _REMAP_DECL in src:
        used = sorted({int(n) for n in re.findall(r"xlt_remap_o\[(\d+)\]", src)})
        decl = "constant uint32_t rp_output_remap_mask [[ function_constant(1) ]];\n" + "".join(
            f"constant const uint rp_output_remap_{n} = (rp_output_remap_mask >> {4 * n}) & 0xF;\n" for n in used)
        src = src.replace(_REMAP_DECL, decl)
        src = re.sub(r"xlt_remap_o\[(\d+)\]", r"rp_output_remap_\1", src)
    if stage == "vs":
        src = src.replace("[[ position ]]", "[[ position, invariant ]]")
    return src


# ---- one program ---------------------------------------------------------------------

@dataclass
class Job:
    program: ub.Program
    params: ub.Params       # merged with the pass's common parameters
    stage: str              # "vs" or "ps"
    container: bytes = b""
    layouts: list = field(default_factory=list)
    semantics: dict = field(default_factory=dict)

    def prepare(self):
        code = ub.dxbc_of(self.program.code)
        self.container, _, self.layouts = dxbc.with_rdef(code, self.params)
        self.semantics = dxbc.input_semantics(code)


@dataclass
class TessJob:
    """A tessellated pass's vertex, hull and domain programs, which become one
    Metal vertex program: HLSLcc turns the vertex shader into a function the
    hull kernel (patchKernel, a compute kernel) calls, and the domain shader
    into the post-tessellation vertex function (xlatMtlMain). The Unity player
    finds both in the vertex program's library and runs the kernel before
    drawing patches; the pass keeps no hull or domain programs on Metal."""
    stages: list            # [vs Job, hs Job, ds Job]

    def prepare(self):
        # The cross-compiled source declares each constant buffer once (in the
        # vertex part), so every stage gets the members any stage uses.
        allp = ub.Params([], [])
        for j in self.stages:
            allp = ub.merge(allp, ub.Params(j.params.cbuffers, []))
        full = {cb.name: cb for cb in allp.cbuffers}
        for j in self.stages:
            j.params = ub.Params([full[cb.name] for cb in j.params.cbuffers], j.params.bindings)
            j.prepare()

    @property
    def containers(self):
        return [j.container for j in self.stages]


def channel_of(semantic: str, index: int):
    """Input semantic -> Unity vertex channel (ShaderChannel)."""
    sem = semantic.upper()
    if sem == "POSITION" and index == 0:
        return 0
    if sem == "NORMAL" and index == 0:
        return 1
    if sem == "TANGENT" and index == 0:
        return 2
    if sem == "COLOR" and index == 0:
        return 3
    if sem == "TEXCOORD" and index < 8:
        return 4 + index
    if sem in ("BLENDWEIGHT", "BLENDWEIGHTS"):
        return 12
    if sem == "BLENDINDICES":
        return 13
    return None


def _metal_type(t: int) -> int:
    return 1 if t == 2 else t     # HLSLcc declares bools as int


def _scalar_control_points(src: str) -> str:
    """HLSLcc reads scalar control point members in the domain shader with a
    swizzle (input.cp[0].CUSTOM_INSTANCE_ID0.x, a uint): drop the swizzle."""
    span = _struct_span(src, "Mtl_ControlPointIn")
    if span is None:
        return src
    for m in re.finditer(r"^\s*(?:float|half|int|uint|bool)\s+(\w+)\s*\[\[", src[span[0]:span[1]], re.M):
        src = re.sub(r"(\bcp\[[^\]]+\]\." + re.escape(m.group(1)) + r")\.x\b", r"\1", src)
    return src


def finish_tess(tj: TessJob, res: dict) -> tuple:
    """hlslcc_tool -c result -> (Metal Program, Metal Params) for the vertex slot."""
    if not res.get("ok"):
        bad = [s.get("error", "") for s in res.get("stages", []) if not s.get("ok")]
        raise ConvertError("hlslcc (tessellation): " + ((bad[0] if bad else "") or res.get("error") or "failed").strip())
    vs, hs, ds = tj.stages
    src = _scalar_control_points("".join(st["source"] for st in res["stages"]))
    events, seen = [], set()
    for k, st in enumerate(res["stages"]):
        for e in st["events"]:
            if e["e"] == "input" and k:
                continue        # the domain's control point inputs are not vertex channels
            key = (e["e"], e.get("name"), e.get("index"))
            if e["e"] in ("cbbind", "texture", "buffer") and key in seen:
                continue
            seen.add(key)
            events.append(e)
    tess = [e for e in events if e["e"] == "tess"]
    kern = [e for e in events if e["e"] == "tesskernel"]
    if len(tess) != 1 or len(kern) != 1:
        raise ConvertError("tessellation: no tessellation info from HLSLcc")
    layouts, names = [], set()
    for j in tj.stages:
        for L in j.layouts:
            if L.name not in names:
                names.add(L.name)
                layouts.append(L)
    params = ub.merge(ub.Params([], []), ds.params)
    params = ub.merge(params, hs.params)
    params = ub.merge(params, vs.params)
    kws = list(vs.program.keywords)
    kws += [k for j in (hs, ds) for k in j.program.keywords if k not in kws]
    prog = ub.Program(vs.program.gpu_type, vs.program.stats, kws, vs.program.code, vs.program.source_map,
                      vs.program.channels, vs.program.version)
    job = Job(prog, params, "vs", b"", layouts, vs.semantics)
    t = tess[0]
    info = (t["partition"], t["winding"], t["maxfactor"], t["patches"], kern[0]["buffers"])
    if min(info[:4]) < 0:
        raise ConvertError(f"tessellation: unsupported mode {info}")
    return finish(job, {"ok": True, "source": src, "events": events}, info)


def finish(job: Job, res: dict, tess: tuple = (0, 0, 0, 0, 0)) -> tuple:
    """HLSLcc result -> (Metal Program, Metal Params)."""
    if not res.get("ok"):
        raise ConvertError("hlslcc: " + (res.get("error") or "failed").strip())
    src = res["source"]
    ev = res["events"]
    lay = Layout(src)
    cb_events = {e["name"]: e for e in ev if e["e"] == "cbbind"}
    by_metal = {}
    for L in job.layouts:
        mname = cb_metal_name(L.name, job.stage)
        by_metal[mname] = L
        if mname not in cb_events:
            continue        # declared but not used: HLSLcc leaves it out
        flexible = re.search(r"const constant (\w+)_Type\* " + re.escape(mname) + r"\b", src)
        if flexible:
            # Unity's flexible instancing buffer: an array of one struct
            (off, name, obj), = L.entries
            stride = (obj.struct_size + 15) & ~15
            lay.rebuild(name + "_Type", [(m.offset, m.name, m) for m in sorted(obj.members, key=lambda x: x.offset)],
                        stride, None)
        else:
            lay.rebuild(mname + "_Type", L.entries, None, mname)
    lay.patch_widened()
    src = unity_conventions(lay.src, job.stage)

    d3d_cbs = {cb.name: cb for cb in job.params.cbuffers}
    d3d_bind = {(b.kind, b.name): b for b in job.params.bindings}
    cbs = [ub.CBuffer("", 0)]
    bindings = []
    for e in ev:
        if e.get("uav"):
            continue        # bound by random write target index, like on D3D11
        if e["e"] == "texture":
            d = d3d_bind.get((ub.KIND_TEXTURE, e["name"]))
            if d is None:
                raise ConvertError(f"texture {e['name']} not in the parameters")
            bindings.append(ub.Binding(e["name"], ub.KIND_TEXTURE, (e["index"], e["sampler"], d.fields[2])))
        elif e["e"] == "buffer":
            d = d3d_bind.get((ub.KIND_BUFFER, e["name"]))
            if d is None:
                raise ConvertError(f"buffer {e['name']} not in the parameters")
            bindings.append(ub.Binding(e["name"], ub.KIND_BUFFER, (e["index"], d.fields[1])))
        elif e["e"] == "image":
            raise ConvertError("UAV in a graphics program")
    for e in ev:
        if e["e"] != "cbbind":
            continue
        L = by_metal.get(e["name"])
        if L is None:
            raise ConvertError(f"constant buffer {e['name']} not declared")
        src_cb = d3d_cbs.get(L.name) or ub.CBuffer(L.name, L.size)
        cb = ub.CBuffer(e["name"], src_cb.size,
                        [ub.Member(m.name, _metal_type(m.type), m.rows, m.cols, m.is_matrix, m.array_size, m.offset)
                         for m in src_cb.members],
                        [ub.Struct(s.name, s.offset, s.array_size, s.struct_size,
                                   [ub.Member(m.name, _metal_type(m.type), m.rows, m.cols, m.is_matrix, m.array_size, m.offset)
                                    for m in s.members]) for s in src_cb.structs])
        cbs.append(cb)
        d = d3d_bind.get((ub.KIND_CBUFFER, L.name))
        bindings.append(ub.Binding(e["name"], ub.KIND_CBUFFER, (e["index"], d.fields[1] if d else 0)))

    channels = []
    if job.stage == "vs":
        # Unity binds vertex channels by input semantic; Metal reads them as
        # attribute(n), and Unity's Metal programs name that target 13 + n
        attr = {}
        for e in ev:
            if e["e"] == "input":
                m = re.match(r"^([A-Za-z_]+?)(\d*)$", e["name"])
                ch = channel_of(m.group(1), int(m.group(2) or 0))
                if ch is not None:
                    attr[ch] = e["index"]
        for source, _ in job.program.channels:
            if source not in attr:
                raise ConvertError(f"vertex channel {source} has no Metal attribute ({sorted(attr)})")
            channels.append((source, 13 + attr[source]))
    gpu = ub.METAL_VS if job.stage == "vs" else ub.METAL_FS
    stereo = "STEREO_INSTANCING_ON" in job.program.keywords
    prog = ub.Program(gpu, (0, 0, 0, 0), list(job.program.keywords), ub.metal_code(src, stereo, tess),
                      job.program.source_map, channels)
    return prog, ub.Params(cbs, bindings)


# ---- a whole Shader -------------------------------------------------------------------

def _segments(t: dict, pi: int) -> list:
    blob = bytes(t["compressedBlob"]) if not isinstance(t["compressedBlob"], bytes) else t["compressedBlob"]
    return [lz4.block.decompress(blob[o:o + c], uncompressed_size=d)
            for o, c, d in zip(t["offsets"][pi], t["compressedLengths"][pi], t["decompressedLengths"][pi])]


def pack_entries(entries: list) -> list:
    """Entries -> decompressed segments with their table, the way Unity splits them."""
    total = 4 + 12 * len(entries) + sum(len(e) for e in entries)
    if total <= SEGMENT_LIMIT:
        return [ub.join_entries(entries)]
    table, segs, cur = [struct.pack("<I", len(entries))], [], bytearray()
    for e in entries:
        if cur and len(cur) + len(e) > SEGMENT_LIMIT:
            segs.append(bytes(cur))
            cur = bytearray()
        table.append(struct.pack("<III", len(cur), len(e), len(segs) + 1))
        cur += e
    segs.append(bytes(cur))
    return [b"".join(table)] + segs


@dataclass
class Stats:
    programs: int = 0
    failed: int = 0
    dropped: int = 0          # programs of passes with a geometry stage (no Metal path)
    errors: dict = field(default_factory=dict)

    def add(self, other: "Stats"):
        self.programs += other.programs
        self.failed += other.failed
        self.dropped += other.dropped
        for k, v in other.errors.items():
            self.errors[k] = self.errors.get(k, 0) + v


def _error_key(msg: str) -> str:
    return re.sub(r"\d+", "N", msg.splitlines()[0])[:160]


def _pass_types(ps: dict) -> set:
    return {sp["m_GpuProgramType"] for sname in STAGES for lst in ps[sname]["m_PlayerSubPrograms"] for sp in lst}


def _no_metal_path(ps: dict) -> bool:
    """A pass with a geometry stage (or anything else but vertex, fragment,
    hull and domain programs) has no Metal path: its vertex shader feeds the
    geometry stage and has no clip-space position, so it cannot stand alone.
    The whole pass is dropped; Unity then treats the subshader as unsupported
    and falls back (to the magenta error shader)."""
    ok = set(ub.DX11_VS) | set(ub.DX11_PS) | {ub.DX11_HS, ub.DX11_DS}
    return not _pass_types(ps) <= ok


def _tessellated(ps: dict) -> bool:
    return bool(_pass_types(ps) & {ub.DX11_HS, ub.DX11_DS})


TESS_STAGES = ("progVertex", "progHull", "progDomain")
TESS_COMBOS = "tess combos"     # jobs key: vertex subprogram key -> [(TessJob key, keyword indices)]
PROGRAM_MASK_HULL_DOMAIN = (1 << 4) | (1 << 5)     # m_ProgramMask bits of the hull and domain stages


def _stage_variants(ps: dict, sname: str, names: dict, entries: list) -> list:
    """[(keyword indices, subprogram, parameter index, Job maker)] of one stage."""
    prog = ps[sname]
    common = ub.params_from_tree(prog["m_CommonParameters"], names)
    out = []
    for lst, pl in zip(prog["m_PlayerSubPrograms"], prog["m_ParameterBlobIndices"]):
        for sp, pidx in zip(lst, pl):
            out.append((frozenset(sp["m_KeywordIndices"]), sp, pidx,
                        lambda sp=sp, pidx=pidx: Job(ub.Program.decode(entries[sp["m_BlobIndex"]]),
                                                     ub.merge(common, ub.Params.decode(entries[pidx])), "vs")))
    return out


def _tess_combos(ps: dict, names: dict, entries: list) -> list:
    """(vertex variant, hull variant, domain variant) triples that Unity would
    pick together: each stage keeps only the keywords it uses (its
    m_SerializedKeywordStateMask), so two variants go together when they agree
    on every keyword both stages know. A vertex variant can pair with several
    domain variants (a keyword only the domain uses): each pairing becomes its
    own Metal vertex program, carrying the keywords of all three."""
    known = {sname: frozenset(ps[sname]["m_SerializedKeywordStateMask"]) for sname in TESS_STAGES}
    var = {sname: _stage_variants(ps, sname, names, entries) for sname in TESS_STAGES}

    def agree(a, sa, b, sb):
        return a & known[sb] == b & known[sa]
    out = []
    for v in var["progVertex"]:
        for h in var["progHull"]:
            if not agree(v[0], "progVertex", h[0], "progHull"):
                continue
            for d in var["progDomain"]:
                if agree(v[0], "progVertex", d[0], "progDomain") and agree(h[0], "progHull", d[0], "progDomain"):
                    out.append((v, h, d))
    return out


def _collect(t: dict):
    """The jobs of one Shader: one per distinct (program, parameters, stage
    block). None when there is nothing to convert."""
    if ub.PLATFORM_D3D11 not in t["platforms"] or ub.PLATFORM_METAL in t["platforms"]:
        return None
    pi = t["platforms"].index(ub.PLATFORM_D3D11)
    entries = ub.split_entries(_segments(t, pi))
    jobs, order = {}, []
    for ss in t["m_ParsedForm"]["m_SubShaders"]:
        for ps in ss["m_Passes"]:
            if _no_metal_path(ps):
                continue
            names = {v: k for k, v in ps["m_NameIndices"]}
            tess = _tessellated(ps)
            if tess:
                combos = jobs.setdefault(TESS_COMBOS, {})
                for v, h, d in _tess_combos(ps, names, entries):
                    vkey = (v[1]["m_BlobIndex"], v[2], id(ps["progVertex"]))
                    key = ("tess", v[1]["m_BlobIndex"], v[2], h[1]["m_BlobIndex"], h[2], d[1]["m_BlobIndex"], d[2],
                           id(ps["progVertex"]))
                    combos.setdefault(vkey, []).append((key, sorted(v[0] | h[0] | d[0])))
                    if key in jobs:
                        continue
                    try:
                        job = TessJob([v[3](), h[3](), d[3]()])
                        job.prepare()
                    except (ValueError, ConvertError, KeyError) as e:
                        job = ConvertError(f"prepare: {e}")
                    jobs[key] = job
                    order.append(key)
            for sname in STAGES:
                if tess and sname in ("progVertex", "progHull", "progDomain"):
                    continue
                prog = ps[sname]
                common = ub.params_from_tree(prog["m_CommonParameters"], names)
                for lst, pl in zip(prog["m_PlayerSubPrograms"], prog["m_ParameterBlobIndices"]):
                    for sp, pidx in zip(lst, pl):
                        gt = sp["m_GpuProgramType"]
                        stage = "vs" if gt in ub.DX11_VS else "ps" if gt in ub.DX11_PS else None
                        if stage is None:
                            continue
                        key = (sp["m_BlobIndex"], pidx, id(prog))
                        if key in jobs:
                            continue
                        try:
                            params = ub.merge(common, ub.Params.decode(entries[pidx]))
                            job = Job(ub.Program.decode(entries[sp["m_BlobIndex"]]), params, stage)
                            job.prepare()
                        except (ValueError, ConvertError, KeyError) as e:
                            job = ConvertError(f"prepare: {e}")
                        jobs[key] = job
                        order.append(key)
    return pi, jobs, order


def convert_shaders(trees: list, tr: Translator, strict: bool = False) -> list:
    """Shader type trees with D3D11 programs -> type trees with Metal programs
    (platform 14 instead of 4), translated in one batch. Returns a list of
    (tree, Stats); tree is None when there was nothing to convert."""
    plans = [_collect(t) for t in trees]
    keys = [(i, k) for i, pl in enumerate(plans) if pl for k in pl[2] if isinstance(pl[1][k], Job)]
    results = tr.run([plans[i][1][k].container for i, k in keys])
    tkeys = [(i, k) for i, pl in enumerate(plans) if pl for k in pl[2] if isinstance(pl[1][k], TessJob)]
    tresults = tr.run_chains([plans[i][1][k].containers for i, k in tkeys]) if tkeys else []
    done = [{} for _ in trees]
    for (i, k), res in zip(keys, results):
        try:
            done[i][k] = finish(plans[i][1][k], res)
        except ConvertError as e:
            done[i][k] = e
    for (i, k), res in zip(tkeys, tresults):
        try:
            done[i][k] = finish_tess(plans[i][1][k], res)
        except ConvertError as e:
            done[i][k] = e
    out = []
    for t, pl, d in zip(trees, plans, done):
        if pl is None:
            out.append((None, Stats()))
            continue
        for k in pl[2]:
            d.setdefault(k, pl[1][k])
        d[TESS_COMBOS] = pl[1].get(TESS_COMBOS, {})
        out.append(_apply(t, pl[0], d, strict))
    return out


def convert_shader(t: dict, tr: Translator, strict: bool = False) -> tuple:
    return convert_shaders([t], tr, strict)[0]


def _apply(t: dict, pi: int, done: dict, strict: bool) -> tuple:
    st = Stats()
    parsed = t["m_ParsedForm"]

    # new entries, shared where equal
    out_entries, index = [], {}

    def add(b: bytes) -> int:
        if b not in index:
            index[b] = len(out_entries)
            out_entries.append(b)
        return index[b]

    for ss in parsed["m_SubShaders"]:
        for ps in ss["m_Passes"]:
            if ub.PLATFORM_D3D11 in ps["m_Platforms"]:
                ps["m_Platforms"] = [ub.PLATFORM_METAL if p == ub.PLATFORM_D3D11 else p for p in ps["m_Platforms"]]
            whole = _no_metal_path(ps)
            tess = not whole and _tessellated(ps)
            if tess:
                # the vertex program carries the hull and domain stages now
                mask = set()
                for sname in TESS_STAGES:
                    mask |= set(ps[sname]["m_SerializedKeywordStateMask"])
                ps["progVertex"]["m_SerializedKeywordStateMask"] = sorted(mask)
                ps["m_ProgramMask"] &= ~PROGRAM_MASK_HULL_DOMAIN
            for sname in STAGES:
                prog = ps[sname]
                new_lists, new_pl = [], []
                for lst, pl in zip(prog["m_PlayerSubPrograms"], prog["m_ParameterBlobIndices"]):
                    nl, npl = [], []
                    for sp, pidx in zip(lst, pl):
                        gt = sp["m_GpuProgramType"]
                        if tess and gt in (ub.DX11_HS, ub.DX11_DS):
                            continue    # merged into the vertex program (TessJob)
                        if whole or (gt not in ub.DX11_VS and gt not in ub.DX11_PS):
                            st.dropped += 1
                            continue
                        key = (sp["m_BlobIndex"], pidx, id(prog))
                        variants = done[TESS_COMBOS].get(key, []) if tess and sname == "progVertex" else [(key, None)]
                        for key, kwidx in variants:
                            r = done[key]
                            st.programs += 1
                            if isinstance(r, Exception):
                                st.failed += 1
                                k = _error_key(str(r))
                                st.errors[k] = st.errors.get(k, 0) + 1
                                if strict:
                                    raise ConvertError(str(r))
                                continue
                            mp, mpar = r
                            nsp = dict(sp)
                            nsp["m_BlobIndex"] = add(mp.encode())
                            nsp["m_GpuProgramType"] = mp.gpu_type
                            if kwidx is not None:
                                nsp["m_KeywordIndices"] = kwidx
                            nl.append(nsp)
                            npl.append(add(mpar.encode()))
                    new_lists.append(nl)
                    new_pl.append(npl)
                prog["m_PlayerSubPrograms"] = new_lists
                prog["m_ParameterBlobIndices"] = new_pl
                # every Metal parameter table is complete: nothing is common
                prog["m_CommonParameters"] = ub.empty_tree()

    segs = pack_entries(out_entries)
    comp = [lz4.block.compress(s, store_size=False) for s in segs]
    offs, pos = [], 0
    for c in comp:
        offs.append(pos)
        pos += len(c)
    t["platforms"] = [ub.PLATFORM_METAL]
    t["offsets"] = [offs]
    t["compressedLengths"] = [[len(c) for c in comp]]
    t["decompressedLengths"] = [[len(s) for s in segs]]
    t["compressedBlob"] = b"".join(comp)
    t["stageCounts"] = [t["stageCounts"][pi]]
    return t, st


# ---- compute shaders --------------------------------------------------------------------

RENDERER_D3D11 = 2
RENDERER_METAL = 16
METAL_COMPUTE_MAGIC = 0xDEADCAFE


def metal_compute_code(source: str, tgs) -> bytes:
    # Unity's Metal kernels: magic, version 2, offset of the source (20), the
    # thread group size as three u16 and a fourth u16 that is 1 in every
    # kernel we have seen (the Mac player's own resources), then MSL whose
    # entry point is computeMain
    return struct.pack("<3I4H", METAL_COMPUTE_MAGIC, 2, 20, tgs[0], tgs[1], tgs[2], 1) + source.encode("utf8")


def _compute_params(v: dict, uv: dict) -> ub.Params:
    cbs, bindings = [ub.CBuffer("", 0)], []
    for cb, ci in zip(uv["cbs"], uv["cbVariantIndices"]):
        src = v["constantBuffers"][ci]
        members = [ub.Member(p["name"], p["type"], p["rowCount"], p["colCount"], 1 if p["rowCount"] > 1 else 0,
                             p["arraySize"], p["offset"]) for p in src["params"]]
        cbs.append(ub.CBuffer(cb["name"], src["byteSize"], members))
        bindings.append(ub.Binding(cb["name"], ub.KIND_CBUFFER, (cb["bindPoint"], 0)))
    for t in uv["textures"]:
        bindings.append(ub.Binding(t["name"], ub.KIND_TEXTURE, (t["bindPoint"], t["samplerBindPoint"], t["texDimension"])))
    for b in uv["inBuffers"]:
        bindings.append(ub.Binding(b["name"], ub.KIND_BUFFER, (b["bindPoint"], b["texDimension"])))
    for b in uv["outBuffers"]:
        bindings.append(ub.Binding(b["name"], ub.KIND_UAV, (b["bindPoint"], b["texDimension"])))
    for smp in uv["builtinSamplers"]:
        bindings.append(ub.Binding("", ub.KIND_SAMPLER, (smp["bindPoint"], smp["sampler"])))
    return ub.Params(cbs, bindings)


def finish_compute(v: dict, uv: dict, layouts: list, res: dict) -> dict:
    """HLSLcc result for one kernel variant -> its Metal uniqueVariant."""
    if not res.get("ok"):
        raise ConvertError("hlslcc: " + (res.get("error") or "failed").strip())
    ev = res["events"]
    lay = Layout(res["source"])
    cb_events = {e["name"]: e["index"] for e in ev if e["e"] == "cbbind"}
    for L in layouts:
        mname = cb_metal_name(L.name, "cs")
        if mname in cb_events:
            lay.rebuild(mname + "_Type", L.entries, None, mname)
    lay.patch_widened()
    src = unity_conventions(lay.src, "cs")
    by_name = {}
    for key in ("textures", "inBuffers", "outBuffers"):
        for b in uv[key]:
            by_name[(key, b["name"])] = b
    out = dict(uv)
    out["cbs"], out["cbVariantIndices"] = [], []
    for cb, ci in zip(uv["cbs"], uv["cbVariantIndices"]):
        mname = cb_metal_name(cb["name"], "cs")
        if mname in cb_events:
            out["cbs"].append(dict(cb, name=mname, bindPoint=cb_events[mname]))
            out["cbVariantIndices"].append(ci)
    out["textures"], out["inBuffers"], out["outBuffers"] = [], [], []
    for e in ev:
        if e["e"] not in ("texture", "buffer"):
            continue
        uav = bool(e.get("uav"))
        if e["e"] == "texture" and not uav:
            d = by_name.get(("textures", e["name"])) or by_name.get(("inBuffers", e["name"]))
            key = "textures" if ("textures", e["name"]) in by_name else "inBuffers"
        else:
            key = "outBuffers" if uav else "inBuffers"
            d = by_name.get((key, e["name"]))
        if d is None:
            raise ConvertError(f"{e['e']} {e['name']} not in the kernel's bindings")
        nb = dict(d, bindPoint=e["index"])
        if key == "textures":
            nb["samplerBindPoint"] = e["sampler"]
        out[key].append(nb)
    out["builtinSamplers"] = []      # inline samplers are constexpr in Metal
    out["code"] = metal_compute_code(src, uv["threadGroupSize"])
    return out


def convert_compute(trees: list, tr: Translator) -> list:
    """ComputeShader type trees -> the same with a Metal variant next to each
    D3D11 one. Returns [(tree or None, Stats)]."""
    jobs = []           # (tree index, variant index, kernel index, unique variant index, layouts)
    blobs = []
    eligible = set()    # trees with D3D11 variants and no Metal one
    for ti, t in enumerate(trees):
        renderers = [v["targetRenderer"] for v in t["variants"]]
        if RENDERER_METAL in renderers or RENDERER_D3D11 not in renderers:
            continue
        eligible.add(ti)
        for vi, v in enumerate(t["variants"]):
            if v["targetRenderer"] != RENDERER_D3D11:
                continue
            for ki, k in enumerate(v["kernels"]):
                for ui, uv in enumerate(k["uniqueVariants"]):
                    try:
                        code = bytes(uv["code"])
                        cont, _, layouts = dxbc.with_rdef(ub.dxbc_of(code), _compute_params(v, uv))
                    except (ValueError, KeyError, ConvertError) as e:
                        jobs.append((ti, vi, ki, ui, ConvertError(f"prepare: {e}")))
                        continue
                    jobs.append((ti, vi, ki, ui, layouts))
                    blobs.append(cont)
    results = iter(tr.run(blobs))
    new = {}
    stats = [Stats() for _ in trees]
    for ti, vi, ki, ui, layouts in jobs:
        st = stats[ti]
        st.programs += 1
        uv = trees[ti]["variants"][vi]["kernels"][ki]["uniqueVariants"][ui]
        try:
            if isinstance(layouts, Exception):
                raise layouts
            r = finish_compute(trees[ti]["variants"][vi], uv, layouts, next(results))
        except ConvertError as e:
            st.failed += 1
            k = _error_key(str(e))
            st.errors[k] = st.errors.get(k, 0) + 1
            r = None
        new[(ti, vi, ki, ui)] = r
    out = []
    for ti, t in enumerate(trees):
        # A shader whose kernels were all stripped from the build (no unique
        # variants) still gets a Metal variant: FindKernel looks the kernel
        # name up in the current renderer's variant and throws without one.
        if ti not in eligible:
            out.append((None, stats[ti]))
            continue
        variants = list(t["variants"])
        for vi, v in enumerate(t["variants"]):
            if v["targetRenderer"] != RENDERER_D3D11:
                continue
            mv = dict(v, targetRenderer=RENDERER_METAL)
            mv["constantBuffers"] = [dict(cb, name=cb_metal_name(cb["name"], "cs")) for cb in v["constantBuffers"]]
            kernels = []
            for ki, k in enumerate(v["kernels"]):
                uvs = []
                for ui, uv in enumerate(k["uniqueVariants"]):
                    r = new.get((ti, vi, ki, ui))
                    # a kernel variant HLSLcc could not translate keeps an
                    # empty program: dispatching it fails instead of the load
                    uvs.append(r if r is not None else dict(uv, code=b"", cbs=[], cbVariantIndices=[], textures=[],
                                                            inBuffers=[], outBuffers=[], builtinSamplers=[]))
                kernels.append(dict(k, uniqueVariants=uvs))
            mv["kernels"] = kernels
            variants.append(mv)
        out.append((dict(t, variants=variants), stats[ti]))
    return out
