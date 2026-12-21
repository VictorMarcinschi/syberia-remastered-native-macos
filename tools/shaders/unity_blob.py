"""Unity 2022.3 shader blob codec (player data, format version 202012090).

A Shader object keeps, per graphics platform, an LZ4-compressed blob split
into segments. Each decompressed segment 0 starts with a table:

    u32 count; count x { u32 offset, u32 length, u32 segment }

and the entries are either GPU programs or parameter tables. Which is which
comes from the Shader's type tree: m_PlayerSubPrograms (m_BlobIndex) point at
programs, m_ParameterBlobIndices at parameter tables.

Program entry:
    u32 version (202012090), u32 gpu_program_type, 4 x u32 statistics,
    u32 keyword_count, keyword strings, byte[] code (aligned),
    vertex channel bindings: i32 source_map, i32 count, count x (i32 source, i32 target)

Parameter entry (names are inline strings, unlike the type tree's name
indices):
    u32 version
    i32 cbuffer_count, cbuffer_count x ConstantBuffer
        (the first one is unnamed: the "globals" that live outside any cbuffer)
    i32 binding_count, binding_count x { string name, i32 kind, fields }
        kind 0 texture  { index, sampler_index (-1 none), dim2 = unity_dim << 1 | multisampled }
        kind 1 cbuffer  { index, array_size }
        kind 2 buffer   { index, array_size }
        kind 4 sampler  { index, sampler_state }   (name empty: an inline sampler)
    ConstantBuffer = string name, i32 size, i32 n, n x Member, i32 s, s x Struct
    Member = string name, i32 type, i32 rows, i32 cols, i32 is_matrix, i32 array_size, i32 offset
    Struct = string name, i32 offset, i32 array_size, i32 struct_size, i32 n, n x Member

Every decoder here re-encodes to the same bytes (see selftest()).
Our code; no game data.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

VERSION = 202012090

# GPU program types (ShaderGpuProgramType)
DX11_VS = (15, 16)
DX11_PS = (17, 18)
DX11_GS = (19, 20)
DX11_HS = 21
DX11_DS = 22
METAL_VS = 23
METAL_FS = 24

# Shader compiler platforms
PLATFORM_D3D11 = 4
PLATFORM_METAL = 14

KIND_TEXTURE, KIND_CBUFFER, KIND_BUFFER, KIND_SAMPLER = 0, 1, 2, 4
KIND_UAV = 3    # ours only: compute programs' UAVs, never written to a blob
KIND_FIELDS = {KIND_TEXTURE: 3, KIND_CBUFFER: 2, KIND_BUFFER: 2, KIND_SAMPLER: 2}


class Reader:
    def __init__(self, b: bytes, pos: int = 0):
        self.b, self.i = b, pos

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.b, self.i)[0]
        self.i += 4
        return v

    def u32(self) -> int:
        v = struct.unpack_from("<I", self.b, self.i)[0]
        self.i += 4
        return v

    def string(self) -> str:
        n = self.u32()
        if n > len(self.b) - self.i:
            raise ValueError(f"string of {n} bytes at {self.i - 4}")
        s = self.b[self.i:self.i + n].decode("utf8")
        self.i += (n + 3) & ~3
        return s

    def bytes_aligned(self) -> bytes:
        n = self.u32()
        v = self.b[self.i:self.i + n]
        if len(v) != n:
            raise ValueError("truncated byte array")
        self.i += (n + 3) & ~3
        return v

    def done(self) -> bool:
        return self.i == len(self.b)


class Writer:
    def __init__(self):
        self.parts: list[bytes] = []

    def i32(self, v: int):
        self.parts.append(struct.pack("<i", v))

    def u32(self, v: int):
        self.parts.append(struct.pack("<I", v))

    def string(self, s: str):
        b = s.encode("utf8")
        self.u32(len(b))
        self.parts.append(b + b"\0" * (-len(b) % 4))

    def bytes_aligned(self, b: bytes):
        self.u32(len(b))
        self.parts.append(b + b"\0" * (-len(b) % 4))

    def getvalue(self) -> bytes:
        return b"".join(self.parts)


# ---- programs -----------------------------------------------------------------

@dataclass
class Program:
    gpu_type: int
    stats: tuple
    keywords: list
    code: bytes
    source_map: int
    channels: list          # [(source, target)]
    version: int = VERSION

    @staticmethod
    def decode(b: bytes) -> "Program":
        r = Reader(b)
        version, gpu_type = r.u32(), r.u32()
        if version != VERSION:
            raise ValueError(f"program version {version}")
        stats = tuple(r.u32() for _ in range(4))
        keywords = [r.string() for _ in range(r.u32())]
        code = r.bytes_aligned()
        source_map, n = r.i32(), r.i32()
        channels = [(r.i32(), r.i32()) for _ in range(n)]
        if not r.done():
            raise ValueError(f"{len(b) - r.i} bytes after the channel bindings")
        return Program(gpu_type, stats, keywords, code, source_map, channels, version)

    def encode(self) -> bytes:
        w = Writer()
        w.u32(self.version)
        w.u32(self.gpu_type)
        for s in self.stats:
            w.u32(s)
        w.u32(len(self.keywords))
        for k in self.keywords:
            w.string(k)
        w.bytes_aligned(self.code)
        w.i32(self.source_map)
        w.i32(len(self.channels))
        for s, t in self.channels:
            w.i32(s)
            w.i32(t)
        return w.getvalue()


# Unity's Metal programs: a header, the entry point name, then MSL source.
METAL_MAGIC = 0xF00DCAFE
METAL_ENTRY = "xlatMtlMain"


def metal_code(source: str, stereo_instancing: bool = False, tess: tuple = (0, 0, 0, 0, 0)) -> bytes:
    # The words after the magic and the name offset are the same in every
    # Metal program Unity 2022.3 built that we have seen (the Editor's own
    # resources): 6, 60, five zeros, a feature word (39 for stereo instancing
    # variants, else 37), -1, 0. The five words are tessellation state, which
    # the player reads for a vertex program that also holds a hull kernel
    # (patchKernel): the partition mode, the output winding, the maximum factor
    # and the patches per thread group (what HLSLcc's OnTessellationInfo
    # reports), then the number of buffer slots before the kernel's own
    # control point / tess factor / patch info buffers (OnTessellationKernelInfo).
    hdr = struct.pack("<II2I5Ii2I", METAL_MAGIC, 48, 6, 60, *tess,
                      39 if stereo_instancing else 37, 0xFFFFFFFF, 0)
    assert len(hdr) == 48
    return hdr + METAL_ENTRY.encode() + b"\0" + source.encode("utf8")


def metal_source(code: bytes) -> str:
    magic, off = struct.unpack_from("<II", code, 0)
    if magic != METAL_MAGIC:
        return code.decode("utf8", "replace")
    end = code.index(b"\0", off)
    return code[end + 1:].decode("utf8", "replace")


def dxbc_of(code: bytes) -> bytes:
    """D3D11 program code: a 38-byte Unity prefix, then the DXBC container."""
    i = code.find(b"DXBC")
    if i < 0:
        raise ValueError("no DXBC container")
    return code[i:]


# ---- parameter tables -----------------------------------------------------------

@dataclass
class Member:
    name: str
    type: int          # 0 float, 1 int, 2 bool, 3 half, 4 short, 5 uint (ShaderParamType)
    rows: int
    cols: int
    is_matrix: int
    array_size: int
    offset: int

    @staticmethod
    def decode(r: Reader) -> "Member":
        return Member(r.string(), r.i32(), r.i32(), r.i32(), r.i32(), r.i32(), r.i32())

    def encode(self, w: Writer):
        w.string(self.name)
        for v in (self.type, self.rows, self.cols, self.is_matrix, self.array_size, self.offset):
            w.i32(v)


@dataclass
class Struct:
    name: str
    offset: int
    array_size: int
    struct_size: int
    members: list

    @staticmethod
    def decode(r: Reader) -> "Struct":
        name, off, arr, size = r.string(), r.i32(), r.i32(), r.i32()
        return Struct(name, off, arr, size, [Member.decode(r) for _ in range(r.i32())])

    def encode(self, w: Writer):
        w.string(self.name)
        w.i32(self.offset)
        w.i32(self.array_size)
        w.i32(self.struct_size)
        w.i32(len(self.members))
        for m in self.members:
            m.encode(w)


@dataclass
class CBuffer:
    name: str
    size: int
    members: list = field(default_factory=list)
    structs: list = field(default_factory=list)

    @staticmethod
    def decode(r: Reader) -> "CBuffer":
        name, size = r.string(), r.i32()
        members = [Member.decode(r) for _ in range(r.i32())]
        structs = [Struct.decode(r) for _ in range(r.i32())]
        return CBuffer(name, size, members, structs)

    def encode(self, w: Writer):
        w.string(self.name)
        w.i32(self.size)
        w.i32(len(self.members))
        for m in self.members:
            m.encode(w)
        w.i32(len(self.structs))
        for s in self.structs:
            s.encode(w)


@dataclass
class Binding:
    name: str
    kind: int
    fields: tuple

    @property
    def index(self) -> int:
        return self.fields[0]


@dataclass
class Params:
    cbuffers: list          # [CBuffer]; [0] is the unnamed globals
    bindings: list          # [Binding]
    version: int = VERSION

    @staticmethod
    def decode(b: bytes) -> "Params":
        r = Reader(b)
        version = r.u32()
        if version != VERSION:
            raise ValueError(f"parameter version {version}")
        cbs = [CBuffer.decode(r) for _ in range(r.i32())]
        bindings = []
        for _ in range(r.i32()):
            name, kind = r.string(), r.i32()
            if kind not in KIND_FIELDS:
                raise ValueError(f"unknown binding kind {kind} ({name})")
            bindings.append(Binding(name, kind, tuple(r.i32() for _ in range(KIND_FIELDS[kind]))))
        if not r.done():
            raise ValueError(f"{len(b) - r.i} bytes after the bindings")
        return Params(cbs, bindings, version)

    def encode(self) -> bytes:
        w = Writer()
        w.u32(self.version)
        w.i32(len(self.cbuffers))
        for cb in self.cbuffers:
            cb.encode(w)
        w.i32(len(self.bindings))
        for bd in self.bindings:
            w.string(bd.name)
            w.i32(bd.kind)
            for v in bd.fields:
                w.i32(v)
        return w.getvalue()

    @staticmethod
    def empty() -> "Params":
        return Params([CBuffer("", 0)], [])


# ---- the type tree's m_CommonParameters (names are indices into m_NameIndices) -----

def params_from_tree(tree: dict, names: dict) -> Params:
    """SerializedProgramParameters (type tree dict) -> Params with inline names.

    `names` maps name index -> name (from the pass's m_NameIndices)."""
    nm = lambda i: names.get(i, f"__name{i}")

    def member(p, is_matrix):
        if is_matrix:   # MatrixParameter: rows given, 4 columns
            return Member(nm(p["m_NameIndex"]), p["m_Type"], p["m_RowCount"], 4, 1, p["m_ArraySize"], p["m_Index"])
        return Member(nm(p["m_NameIndex"]), p["m_Type"], 1, p["m_Dim"], 0, p["m_ArraySize"], p["m_Index"])

    globals_cb = CBuffer("", 0)
    globals_cb.members += [member(p, False) for p in tree.get("m_VectorParams", [])]
    globals_cb.members += [member(p, True) for p in tree.get("m_MatrixParams", [])]
    cbs = [globals_cb]
    for cb in tree.get("m_ConstantBuffers", []):
        c = CBuffer(nm(cb["m_NameIndex"]), cb["m_Size"])
        c.members += [member(p, False) for p in cb.get("m_VectorParams", [])]
        c.members += [member(p, True) for p in cb.get("m_MatrixParams", [])]
        for s in cb.get("m_StructParams", []):
            mem = [member(p, False) for p in s.get("m_VectorMembers", [])] + \
                  [member(p, True) for p in s.get("m_MatrixMembers", [])]
            c.structs.append(Struct(nm(s["m_NameIndex"]), s["m_Index"], s["m_ArraySize"], s["m_StructSize"], mem))
        cbs.append(c)
    bindings = []
    for t in tree.get("m_TextureParams", []):
        bindings.append(Binding(nm(t["m_NameIndex"]), KIND_TEXTURE,
                                (t["m_Index"], t["m_SamplerIndex"], (t["m_Dim"] << 1) | int(bool(t["m_MultiSampled"])))))
    for b in tree.get("m_ConstantBufferBindings", []):
        bindings.append(Binding(nm(b["m_NameIndex"]), KIND_CBUFFER, (b["m_Index"], b["m_ArraySize"])))
    for b in tree.get("m_BufferParams", []):
        bindings.append(Binding(nm(b["m_NameIndex"]), KIND_BUFFER, (b["m_Index"], b["m_ArraySize"])))
    for s in tree.get("m_Samplers", []):
        bindings.append(Binding("", KIND_SAMPLER, (s["bindPoint"], s["sampler"])))
    if tree.get("m_UAVParams"):
        raise ValueError("UAV parameters in a graphics program are not handled")
    return Params(cbs, bindings)


def tree_is_empty(tree: dict) -> bool:
    return not any(tree.get(k) for k in ("m_VectorParams", "m_MatrixParams", "m_TextureParams", "m_BufferParams",
                                         "m_ConstantBuffers", "m_ConstantBufferBindings", "m_UAVParams", "m_Samplers"))


def empty_tree() -> dict:
    return {k: [] for k in ("m_VectorParams", "m_MatrixParams", "m_TextureParams", "m_BufferParams",
                            "m_ConstantBuffers", "m_ConstantBufferBindings", "m_UAVParams", "m_Samplers")}


def merge(common: Params, own: Params) -> Params:
    """The parameters a program sees: the pass's common ones plus its own."""
    cbs = {cb.name: CBuffer(cb.name, cb.size, list(cb.members), list(cb.structs)) for cb in common.cbuffers}
    order = [cb.name for cb in common.cbuffers]
    for cb in own.cbuffers:
        if cb.name in cbs:
            have = {m.name for m in cbs[cb.name].members}
            cbs[cb.name].members += [m for m in cb.members if m.name not in have]
            haves = {s.name for s in cbs[cb.name].structs}
            cbs[cb.name].structs += [s for s in cb.structs if s.name not in haves]
            cbs[cb.name].size = max(cbs[cb.name].size, cb.size)
        else:
            cbs[cb.name] = CBuffer(cb.name, cb.size, list(cb.members), list(cb.structs))
            order.append(cb.name)
    if "" not in cbs:
        cbs[""] = CBuffer("", 0)
        order.insert(0, "")
    order.remove("")
    order.insert(0, "")
    seen = set()
    bindings = []
    for bd in own.bindings + common.bindings:
        key = (bd.kind, bd.name, bd.fields[0] if bd.kind == KIND_SAMPLER else None)
        if key in seen:
            continue
        seen.add(key)
        bindings.append(bd)
    return Params([cbs[n] for n in order], bindings)


# ---- segment tables ----------------------------------------------------------------

def split_entries(segments: list) -> list:
    """Decompressed segments -> list of entry bytes (by blob index)."""
    d0 = segments[0]
    n = struct.unpack_from("<I", d0, 0)[0]
    out = []
    for k in range(n):
        off, ln, seg = struct.unpack_from("<III", d0, 4 + 12 * k)
        out.append(segments[seg][off:off + ln])
    return out


def join_entries(entries: list) -> bytes:
    """Entries -> one segment (segment 0) with its table."""
    n = len(entries)
    pos = 4 + 12 * n
    table, body = [struct.pack("<I", n)], []
    for e in entries:
        table.append(struct.pack("<III", pos if e else 0, len(e), 0))
        body.append(e)
        pos += len(e)
    return b"".join(table + body)


def selftest(entries: list, program_indices: set, param_indices: set) -> None:
    for k in program_indices:
        if Program.decode(entries[k]).encode() != entries[k]:
            raise AssertionError(f"program {k} does not round-trip")
    for k in param_indices:
        if Params.decode(entries[k]).encode() != entries[k]:
            raise AssertionError(f"parameters {k} do not round-trip")
