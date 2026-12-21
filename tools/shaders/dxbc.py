"""DXBC containers: read the resource declarations of a shader model 4/5
program and give it back the reflection chunk (RDEF) that Unity strips.

Unity keeps D3D11 programs as ISGN/OSGN(/PCSG)/SHDR|SHEX only; names and
constant buffer layouts live in its own parameter tables (unity_blob.Params).
HLSLcc needs RDEF to translate, so build_rdef() makes one from both: the
declarations say what each register is, the parameters say what it is called
and what a constant buffer holds.

The RDEF written here has what HLSLcc's reflect.cpp reads, laid out as fxc
lays it out. Our code; no game data.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

import unity_blob as ub

# ---- container -----------------------------------------------------------------


def chunks(dxbc: bytes) -> list:
    if dxbc[:4] != b"DXBC":
        raise ValueError("not a DXBC container")
    n = struct.unpack_from("<I", dxbc, 28)[0]
    out = []
    for off in struct.unpack_from(f"<{n}I", dxbc, 32):
        tag = dxbc[off:off + 4]
        size = struct.unpack_from("<I", dxbc, off + 4)[0]
        out.append((tag, dxbc[off + 8:off + 8 + size]))
    return out


def container(parts: list) -> bytes:
    """(tag, data) chunks -> DXBC container (checksum left zero: nothing here checks it)."""
    hdr = 32 + 4 * len(parts)
    offs, body, pos = [], [], hdr
    for tag, data in parts:
        offs.append(pos)
        pad = b"\0" * (-len(data) % 4)
        body.append(tag + struct.pack("<I", len(data) + len(pad)) + data + pad)
        pos += 8 + len(data) + len(pad)
    head = b"DXBC" + b"\0" * 16 + struct.pack("<III", 1, pos, len(parts)) + struct.pack(f"<{len(parts)}I", *offs)
    return head + b"".join(body)


# ---- declarations in SHDR/SHEX -------------------------------------------------------

# opcodes (d3d11TokenizedProgramFormat)
OP_CUSTOMDATA = 0x35
OP_DCL_RESOURCE = 0x58
OP_DCL_CONSTANT_BUFFER = 0x59
OP_DCL_SAMPLER = 0x5A
OP_DCL_UAV_TYPED = 0x9C
OP_DCL_UAV_RAW = 0x9D
OP_DCL_UAV_STRUCTURED = 0x9E
OP_DCL_RESOURCE_RAW = 0xA1
OP_DCL_RESOURCE_STRUCTURED = 0xA2
OP_IMM_ATOMIC_ALLOC = 0xB2
OP_IMM_ATOMIC_CONSUME = 0xB3

# D3D10_SB_RESOURCE_DIMENSION -> D3D_SRV_DIMENSION (RDEF)
SB_TO_SRV_DIM = {1: 1, 2: 2, 3: 4, 4: 6, 5: 8, 6: 9, 7: 3, 8: 5, 9: 7, 10: 10, 11: 11, 12: 1}
# D3D10_SB_RESOURCE_DIMENSION -> Unity TextureDimension (Tex2D 2, Tex3D 3, Cube 4, Tex2DArray 5, CubeArray 6)
SB_TO_UNITY_DIM = {2: 2, 3: 2, 4: 2, 5: 3, 6: 4, 7: 5, 8: 5, 9: 5, 10: 6}
SB_MULTISAMPLED = {4, 9}

# RDEF resource types (D3D_SHADER_INPUT_TYPE)
SIT_CBUFFER, SIT_TBUFFER, SIT_TEXTURE, SIT_SAMPLER = 0, 1, 2, 3
SIT_UAV_RWTYPED, SIT_STRUCTURED, SIT_UAV_RWSTRUCTURED, SIT_BYTEADDRESS = 4, 5, 6, 7
SIT_UAV_RWBYTEADDRESS, SIT_UAV_APPEND, SIT_UAV_CONSUME, SIT_UAV_RWSTRUCTURED_COUNTER = 8, 9, 10, 11


@dataclass
class Resource:
    kind: str            # "cb", "sampler", "texture", "buffer", "structured", "raw", "uav_typed", "uav_raw", "uav_structured"
    reg: int
    dim: int = 0         # D3D10_SB_RESOURCE_DIMENSION
    samples: int = 0
    ret: int = 0         # return type of the first component (RESOURCE_RETURN_TYPE)
    stride: int = 0
    size: int = 0        # constant buffer size in float4s
    comparison: bool = False
    counter: str = ""    # "append" / "consume": a structured UAV whose hidden counter is used


@dataclass
class ShaderCode:
    program_type: int    # 0 pixel, 1 vertex, 2 geometry, 3 hull, 4 domain, 5 compute
    major: int
    minor: int
    resources: list = field(default_factory=list)


def _operand_reg(tokens: list, i: int, any_index: bool = False):
    """Operand at tokens[i] -> (operand type, indices, index after the operand).
    Relative indices are an error unless any_index (then they read as -1)."""
    tok = tokens[i]
    otype = (tok >> 12) & 0xFF
    idx_dim = (tok >> 20) & 3
    i += 1
    if tok & 0x80000000:          # extended operand token(s)
        while tokens[i] & 0x80000000:
            i += 1
        i += 1
    regs = []
    for d in range(idx_dim):
        rep = (tok >> (22 + 3 * d)) & 7
        if rep == 0:              # immediate32
            regs.append(tokens[i]); i += 1
        elif rep == 1:            # immediate64
            regs.append(tokens[i]); i += 2
        elif any_index:
            if rep in (2, 3):       # relative (+ immediate32 first for 3)
                if rep == 3:
                    i += 1
                _, _, i = _operand_reg(tokens, i, True)
                regs.append(-1)
            elif rep == 4:          # immediate64 + relative
                i += 2
                _, _, i = _operand_reg(tokens, i, True)
                regs.append(-1)
        else:
            raise ValueError(f"declaration with relative index (representation {rep})")
    return otype, regs, i


def parse_code(data: bytes) -> ShaderCode:
    tokens = struct.unpack(f"<{len(data) // 4}I", data)
    ver = tokens[0]
    sc = ShaderCode(program_type=ver >> 16, major=(ver >> 4) & 0xF, minor=ver & 0xF)
    n = tokens[1]
    i = 2
    counters = {}
    while i < n:
        tok = tokens[i]
        op = tok & 0x7FF
        if op == OP_CUSTOMDATA:
            length = tokens[i + 1]
        else:
            length = (tok >> 24) & 0x7F
        if length == 0:
            raise ValueError(f"zero-length instruction {op:#x} at token {i}")
        j = i + 1
        if op != OP_CUSTOMDATA and tok & 0x80000000:
            while tokens[j] & 0x80000000:
                j += 1
            j += 1
        if op == OP_DCL_CONSTANT_BUFFER:
            _, regs, _ = _operand_reg(tokens, j)
            sc.resources.append(Resource("cb", regs[0], size=regs[1] if len(regs) > 1 else 0))
        elif op == OP_DCL_SAMPLER:
            _, regs, _ = _operand_reg(tokens, j)
            sc.resources.append(Resource("sampler", regs[0], comparison=((tok >> 11) & 0xF) == 1))
        elif op == OP_DCL_RESOURCE:
            dim = (tok >> 11) & 0x1F
            _, regs, k = _operand_reg(tokens, j)
            ret = tokens[k] & 0xF
            kind = "buffer" if dim == 1 else "texture"
            sc.resources.append(Resource(kind, regs[0], dim=dim, samples=(tok >> 16) & 0x7F, ret=ret))
        elif op == OP_DCL_RESOURCE_RAW:
            _, regs, _ = _operand_reg(tokens, j)
            sc.resources.append(Resource("raw", regs[0], dim=11))
        elif op == OP_DCL_RESOURCE_STRUCTURED:
            _, regs, k = _operand_reg(tokens, j)
            sc.resources.append(Resource("structured", regs[0], dim=12, stride=tokens[k]))
        elif op == OP_DCL_UAV_TYPED:
            dim = (tok >> 11) & 0x1F
            _, regs, k = _operand_reg(tokens, j)
            sc.resources.append(Resource("uav_typed", regs[0], dim=dim, ret=tokens[k] & 0xF))
        elif op == OP_DCL_UAV_RAW:
            _, regs, _ = _operand_reg(tokens, j)
            sc.resources.append(Resource("uav_raw", regs[0], dim=11))
        elif op == OP_DCL_UAV_STRUCTURED:
            _, regs, k = _operand_reg(tokens, j)
            sc.resources.append(Resource("uav_structured", regs[0], dim=12, stride=tokens[k]))
        elif op in (OP_IMM_ATOMIC_ALLOC, OP_IMM_ATOMIC_CONSUME):
            # fxc does not flag counters on the declaration; the RDEF type
            # (append/consume) is what says a UAV has one
            _, _, k = _operand_reg(tokens, j, any_index=True)
            _, regs, _ = _operand_reg(tokens, k, any_index=True)
            counters[regs[0]] = "append" if op == OP_IMM_ATOMIC_ALLOC else "consume"
        i += length
    for r in sc.resources:
        if r.kind == "uav_structured" and r.reg in counters:
            r.counter = counters[r.reg]
    return sc


# ---- inline sampler names -----------------------------------------------------------

def inline_sampler_name(flags: int, reg: int) -> str:
    """Unity's inline sampler state bits -> a name HLSLcc (and Unity) parse back.

    Bits 0-1 filter (0 point, 1 linear, 2 trilinear), then 2 bits of wrap mode
    per axis U, V, W (0 repeat, 1 clamp, 2 mirror, 3 mirror once), bit 8 depth
    comparison."""
    filt = ("point", "linear", "trilinear", "trilinear")[flags & 3]
    wraps = [(flags >> s) & 3 for s in (2, 4, 6)]
    names = ("repeat", "clamp", "mirror", "mirroronce")
    if wraps[0] == wraps[1] == wraps[2]:
        wrap = names[wraps[0]]
    else:
        wrap = "_".join(names[w] + ax for w, ax in zip(wraps, "uvw"))
    cmp = "_compare" if flags & 0x100 else ""
    return f"sampler_{filt}_{wrap}{cmp}_s{reg}"


# ---- RDEF ----------------------------------------------------------------------------

# Unity ShaderParamType -> D3D_SHADER_VARIABLE_TYPE
PARAM_TO_SVT = {0: 3, 1: 2, 2: 1, 3: 3, 4: 2, 5: 19}
SVC_SCALAR, SVC_VECTOR, SVC_MATRIX_ROWS, SVC_MATRIX_COLUMNS, SVC_OBJECT, SVC_STRUCT = range(6)


def _member_size(m: ub.Member) -> int:
    n = max(m.array_size, 1)
    if m.is_matrix:
        regs = m.cols          # column major: one register per column
        one = 16 * (regs - 1) + 4 * m.rows
        return 16 * regs * (n - 1) + one
    return 16 * (n - 1) + 4 * m.cols


class _Blob:
    """RDEF body under construction: fixed-size records first, strings and
    types appended at the end (offsets are from the start of the chunk)."""

    def __init__(self):
        self.data = bytearray()
        self.strings: dict[str, int] = {}

    def at(self) -> int:
        return len(self.data)

    def put(self, fmt: str, *v) -> int:
        o = len(self.data)
        self.data += struct.pack(fmt, *v)
        return o

    def patch(self, o: int, fmt: str, *v):
        struct.pack_into(fmt, self.data, o, *v)

    def string(self, s: str) -> int:
        if s not in self.strings:
            self.strings[s] = len(self.data)
            self.data += s.encode() + b"\0"
            while len(self.data) % 4:
                self.data += b"\xab"
        return self.strings[s]


@dataclass
class CBLayout:
    """A constant buffer as RDEF describes it: entries are (offset, name,
    ub.Member | ub.Struct) in offset order, the order HLSLcc declares them."""
    name: str
    size: int
    entries: list


def build_rdef(code: ShaderCode, params: ub.Params) -> tuple:
    """Reflection chunk for `code`, named and laid out from `params` (merged).
    Returns (chunk, [CBLayout] of the constant buffers it declares)."""
    sm5 = code.major >= 5
    tex_by_reg = {b.fields[0]: b for b in params.bindings if b.kind == ub.KIND_TEXTURE}
    buf_by_reg = {b.fields[0]: b for b in params.bindings if b.kind == ub.KIND_BUFFER}
    cb_by_reg = {b.fields[0]: b for b in params.bindings if b.kind == ub.KIND_CBUFFER}
    inline_by_reg = {b.fields[0]: b for b in params.bindings if b.kind == ub.KIND_SAMPLER}
    uav_by_reg = {b.fields[0]: b for b in params.bindings if b.kind == ub.KIND_UAV}
    sampler_owner = {}
    for b in params.bindings:
        if b.kind == ub.KIND_TEXTURE and b.fields[1] >= 0:
            sampler_owner.setdefault(b.fields[1], b.name)
    cb_by_name = {cb.name: cb for cb in params.cbuffers}

    # one binding record per declared register
    binds = []      # (name, type, ret, dim, samples, reg, flags)
    cbs = []        # (name, CBuffer, size in bytes)
    bind_info = set()   # indices in cbs of structured buffer descriptions
    for r in code.resources:
        if r.kind == "cb":
            b = cb_by_reg.get(r.reg)
            name = b.name if b else ("$Globals" if r.reg == 0 and "$Globals" in cb_by_name else f"cb{r.reg}")
            cb = cb_by_name.get(name) or ub.CBuffer(name, r.size * 16)
            binds.append((name, SIT_CBUFFER, 0, 0, 0, r.reg, 0))
            cbs.append((name, cb, max(cb.size, r.size * 16)))
        elif r.kind == "sampler":
            if r.reg in sampler_owner:
                name = "sampler" + sampler_owner[r.reg]
            elif r.reg in inline_by_reg:
                name = inline_sampler_name(inline_by_reg[r.reg].fields[1], r.reg)
            else:
                name = f"sampler_s{r.reg}"
            binds.append((name, SIT_SAMPLER, 0, 0, 0, r.reg, 2 if r.comparison else 0))
        elif r.kind == "texture":
            b = tex_by_reg.get(r.reg)
            name = b.name if b else f"_t{r.reg}"
            samples = r.samples if r.dim in SB_MULTISAMPLED else 0xFFFFFFFF
            binds.append((name, SIT_TEXTURE, r.ret, SB_TO_SRV_DIM[r.dim], samples, r.reg, 0xC))
        elif r.kind in ("buffer", "structured", "raw"):
            b = buf_by_reg.get(r.reg) or tex_by_reg.get(r.reg)
            name = b.name if b else f"_t{r.reg}"
            sit = {"buffer": SIT_TEXTURE, "structured": SIT_STRUCTURED, "raw": SIT_BYTEADDRESS}[r.kind]
            ret = r.ret if r.kind == "buffer" else 6
            samples = r.stride if r.kind == "structured" else (0xFFFFFFFF if r.kind == "buffer" else 0)
            binds.append((name, sit, ret, SB_TO_SRV_DIM[r.dim], samples, r.reg, 0xC if r.kind == "buffer" else 0))
        else:
            # UAVs: compute programs name them; graphics programs' parameters
            # leave them out (pixel programs get them by SetRandomWriteTarget
            # index) and HLSLcc keeps their register numbers as Metal slots,
            # so there only the name must not collide
            b = uav_by_reg.get(r.reg)
            name = b.name if b else f"_rc_uav{r.reg}"
            if r.kind == "uav_typed":
                binds.append((name, SIT_UAV_RWTYPED, r.ret, SB_TO_SRV_DIM.get(r.dim, 0), 0xFFFFFFFF, r.reg, 0xC))
            elif r.kind == "uav_raw":
                binds.append((name, SIT_UAV_RWBYTEADDRESS, 6, 11, 0, r.reg, 0))
            else:
                sit = {"append": SIT_UAV_APPEND, "consume": SIT_UAV_CONSUME}.get(r.counter, SIT_UAV_RWSTRUCTURED)
                binds.append((name, sit, 6, 1, r.stride, r.reg, 0))
        if r.kind in ("structured", "uav_structured"):
            # HLSLcc reads a structured buffer's stride from the RDEF buffer
            # description named after it (as fxc writes one)
            bind_info.add(len(cbs))
            cbs.append((binds[-1][0], ub.CBuffer(binds[-1][0], r.stride,
                        [ub.Member("$Element", 5, 1, 1, 0, r.stride // 4 if r.stride > 4 else 0, 0)]), r.stride))

    out = _Blob()
    # header: cb count, cb offset, binding count, binding offset, target, flags, creator
    hdr = out.put("<7I", len(cbs), 0, len(binds), 0, (0xFFFE - code.program_type) << 16 | code.major << 4 | code.minor, 0x100, 0)
    if sm5:   # "RD11" and the record sizes fxc writes
        out.put("<4s7I", b"RD11", 60, 24, 32, 40, 36, 12, 0)
    bind_at = out.at()
    for _ in binds:
        out.put("<8I", 0, 0, 0, 0, 0, 0, 0, 0)
    cb_at = out.at()
    for _ in cbs:
        out.put("<6I", 0, 0, 0, 0, 0, 0)
    out.patch(hdr, "<4I", len(cbs), cb_at if cbs else 0, len(binds), bind_at if binds else 0)

    # variables and their types
    var_size = 40 if sm5 else 24
    types: dict = {}

    def type_rec(cls, svt, rows, cols, elems, members=()) -> int:
        key = (cls, svt, rows, cols, elems, tuple(members))
        if key in types:
            return types[key]
        mem_recs = []
        for mname, mtype, moff in members:
            mem_recs.append((out.string(mname), mtype, moff))
        mem_at = 0
        if mem_recs:
            mem_at = out.at()
            for n_, t_, o_ in mem_recs:
                out.put("<3I", n_, t_, o_)
        o = out.put("<6HI", cls, svt, rows, cols, elems, len(members), mem_at)
        if sm5:
            out.put("<4I", 0, 0, 0, 0)
            out.put("<I", 0)
        types[key] = o
        return o

    def member_type(m: ub.Member) -> int:
        svt = PARAM_TO_SVT.get(m.type, 3)
        if m.is_matrix:
            return type_rec(SVC_MATRIX_COLUMNS, svt, m.rows, m.cols, m.array_size)
        cls = SVC_VECTOR if m.cols > 1 else SVC_SCALAR
        return type_rec(cls, svt, 1, m.cols, m.array_size)

    var_lists = []
    for name, cb, size in cbs:
        entries = []
        for m in cb.members:
            entries.append((m.offset, m.name, _member_size(m), member_type(m), m))
        for s in cb.structs:
            mems = []
            for m in sorted(s.members, key=lambda x: x.offset):
                mems.append((m.name, member_type(m), m.offset))
            t = type_rec(SVC_STRUCT, 0, 1, sum(1 for _ in mems), s.array_size, mems)
            entries.append((s.offset, s.name, s.struct_size * max(s.array_size, 1), t, s))
        entries.sort(key=lambda e: e[0])
        var_lists.append(entries)

    layouts = []
    for k, ((name, cb, size), entries) in enumerate(zip(cbs, var_lists)):
        if k not in bind_info:
            layouts.append(CBLayout(name, size, [(e[0], e[1], e[4]) for e in entries]))
        vars_at = out.at() if entries else 0
        recs = []
        for _ in entries:
            recs.append(out.put(f"<{var_size // 4}I", *([0] * (var_size // 4))))
        for rec, (off, vname, vsize, t, _) in zip(recs, entries):
            if sm5:
                out.patch(rec, "<10I", out.string(vname), off, vsize, 2, t, 0, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0)
            else:
                out.patch(rec, "<6I", out.string(vname), off, vsize, 2, t, 0)
        if k in bind_info:      # D3D_CT_RESOURCE_BIND_INFO: the size is the stride
            out.patch(cb_at + 24 * k, "<6I", out.string(name), len(entries), vars_at, size, 0, 3)
        else:
            out.patch(cb_at + 24 * k, "<6I", out.string(name), len(entries), vars_at, (size + 15) & ~15, 0, 0)

    for k, (name, sit, ret, dim, samples, reg, flags) in enumerate(binds):
        out.patch(bind_at + 32 * k, "<8I", out.string(name), sit, ret, dim, samples, reg, 1, flags)
    out.patch(hdr + 24, "<I", out.string("syberia-recomp"))
    return bytes(out.data), layouts


def with_rdef(dxbc: bytes, params: ub.Params) -> tuple:
    """DXBC container with an RDEF chunk built from `params`. Returns
    (container, ShaderCode, [CBLayout])."""
    parts = [(t, d) for t, d in chunks(dxbc) if t != b"RDEF"]
    code_chunk = next((d for t, d in parts if t in (b"SHDR", b"SHEX")), None)
    if code_chunk is None:
        raise ValueError("no SHDR/SHEX chunk")
    sc = parse_code(code_chunk)
    rdef, layouts = build_rdef(sc, params)
    return container([(b"RDEF", rdef)] + parts), sc, layouts


def input_semantics(dxbc: bytes) -> dict:
    """Input register -> (semantic name, index), from ISGN."""
    out = {}
    for tag, d in chunks(dxbc):
        if tag in (b"ISGN", b"ISG1"):
            n = struct.unpack_from("<I", d, 0)[0]
            rec = 24 if tag == b"ISGN" else 32
            for k in range(n):
                base = 8 + rec * k + (4 if tag == b"ISG1" else 0)
                name_off, sem_index, sysval, comp, reg, mask = struct.unpack_from("<6I", d, base)
                end = d.index(b"\0", name_off)
                out[reg] = (d[name_off:end].decode(), sem_index)
    return out
