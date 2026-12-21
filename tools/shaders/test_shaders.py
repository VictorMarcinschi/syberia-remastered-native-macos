#!/usr/bin/env python3
"""Self-contained checks for the shader converter (no game data needed).

    .venv/bin/python -I tools/shaders/test_shaders.py [--metal]

Checks the D3D11-layout rebuild of HLSLcc's Metal structs, the parameter and
program codecs, and the inline sampler names. With --metal it also compiles
the rebuilt structs with the Metal framework (needs metal_check from
build_hlslcc.sh) and checks every member's offset there. Our code.
"""
import os
import re
import subprocess
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dxbc                 # noqa: E402
import metal_shaders as ms  # noqa: E402
import unity_blob as ub     # noqa: E402

fails = 0


def check(cond, what):
    global fails
    if not cond:
        fails += 1
        print("FAIL:", what)


def M(name, off, cols=4, rows=1, arr=0, mat=0, t=0):
    return ub.Member(name, t, rows, cols, mat, arr, off)


# HLSLcc's natural packing of a cbuffer whose D3D11 layout has gaps, a float3
# sharing its register, a misaligned float2 and float/float2 arrays.
SRC = """#include <metal_stdlib>
using namespace metal;
struct FGlobals_Type
{
    float4 _A;
    float3 _Pos;
    float _W;
    float2 _Odd;
    float _Arr[3];
    float2 _Arr2[2];
    float4 hlslcc_mtx4x4_M[4];
};

fragment float4 xlatMtlMain(constant FGlobals_Type& FGlobals [[ buffer(0) ]])
{
    float4 r = FGlobals._A;
    r.x += FGlobals._Arr[int(r.y)] + FGlobals._Arr2[1].y;
    return r;
}
"""
ENTRIES = [(0, "_A", M("_A", 0)), (32, "_Pos", M("_Pos", 32, 3)), (44, "_W", M("_W", 44, 1)),
           (52, "_Odd", M("_Odd", 52, 2)), (64, "_Arr", M("_Arr", 64, 1, arr=3)),
           (112, "_Arr2", M("_Arr2", 112, 2, arr=2)), (144, "_M", M("_M", 144, 4, 4, mat=1))]
EXPECT = {"_A": 0, "_Pos": 32, "_W": 44, "_Odd": 52, "_Arr": 64, "_Arr2": 112, "hlslcc_mtx4x4_M": 144}

lay = ms.Layout(SRC)
lay.rebuild("FGlobals_Type", ENTRIES, None, "FGlobals")
lay.patch_widened()
out = lay.src
check("packed_float3 _Pos;" in out, "float3 sharing its register becomes packed")
check("packed_float2 _Odd;" in out, "float2 at offset 52 becomes packed")
check("float4 _Arr[3];" in out and "float4 _Arr2[2];" in out, "float/float2 arrays widened to float4")
check("FGlobals._Arr[int(r.y)].x" in out and "FGlobals._Arr2[1].xy.y" in out, "widened array uses patched")


def offsets(src, name):
    """Member offsets of struct `name` laid out with Metal rules (as the
    rebuild computed them), from its declarations."""
    a, b = ms._struct_span(src, name)
    res, cur = {}, 0
    for line in src[a:b].split("\n"):
        m = ms._DECL.match(line)
        if not m:
            continue
        size, align, _, _ = ms.Layout(src)._type_info(m.group(2))
        cur = (cur + align - 1) // align * align
        res[m.group(3)] = cur
        cur += size * max(int(m.group(4) or 0), 1)
    return res


got = offsets(out, "FGlobals_Type")
for k, v in EXPECT.items():
    check(got.get(k) == v, f"{k} at {got.get(k)}, D3D11 offset {v}")

# a struct-array instancing buffer: element stride follows the D3D11 struct size
SRC2 = """struct UnityInstancing_PerDraw0_Type
{
    unity_Builtins0Array_Type unity_Builtins0Array[2];
};
struct unity_Builtins0Array_Type
{
    float4 hlslcc_mtx4x4unity_ObjectToWorldArray[4];
    float unity_LODFadeArray;
};
"""
S = ub.Struct("unity_Builtins0Array", 0, 2, 68, [M("unity_ObjectToWorldArray", 0, 4, 4, mat=1),
                                                  M("unity_LODFadeArray", 64, 1)])
lay2 = ms.Layout(SRC2)
lay2.rebuild("UnityInstancing_PerDraw0_Type", [(0, "unity_Builtins0Array", S)], None, "UnityInstancing_PerDraw0")
check(lay2.struct_info.get("unity_Builtins0Array_Type") == (80, 16), f"struct stride {lay2.struct_info}")

# an overlap the D3D11 layout cannot have in Metal is an error, not a silent shift
try:
    ms.Layout(SRC).rebuild("FGlobals_Type", [(0, "_A", M("_A", 0))] + ENTRIES[1:2] + [(36, "_W", M("_W", 36, 1))]
                           + ENTRIES[3:], None, "FGlobals")
    check(False, "overlap detected")
except ms.ConvertError:
    pass

# codecs
p = ub.Params([ub.CBuffer("", 0), ub.CBuffer("$Globals", 64, [M("_Color", 48)], [])],
              [ub.Binding("_MainTex", ub.KIND_TEXTURE, (0, 0, 4)), ub.Binding("$Globals", ub.KIND_CBUFFER, (0, 0)),
               ub.Binding("", ub.KIND_SAMPLER, (1, 85))])
check(ub.Params.decode(p.encode()) == p, "parameter table round trip")
prog = ub.Program(ub.METAL_FS, (0, 0, 0, 0), ["A", "B_C"], ub.metal_code("kernel"), 0, [(0, 13)])
check(ub.Program.decode(prog.encode()) == prog, "program round trip")
check(ub.metal_source(prog.code) == "kernel", "Metal code header")
segs = ms.pack_entries([b"x" * 10, b"y" * 3])
check(ub.split_entries(segs) == [b"x" * 10, b"y" * 3], "entry table")
big = [bytes([i]) * (3 << 20) for i in range(5)]
check(ub.split_entries(ms.pack_entries(big)) == big, "entries over several segments")

# inline sampler names parse back the way HLSLcc reads them
n = dxbc.inline_sampler_name(0x155, 2)
check("linear" in n and "clamp" in n and "compare" in n, f"inline sampler name {n}")
check("point" in dxbc.inline_sampler_name(0x54, 0), "point clamp")
check("trilinear" in dxbc.inline_sampler_name(0x56, 0), "trilinear clamp")

# unity conventions
fs = ms._REMAP_DECL + "struct O { float4 SV_Target1 [[ color(xlt_remap_o[1]) ]]; };"
fs = ms.unity_conventions(fs, "ps")
check("function_constant(1)" in fs and "(rp_output_remap_mask >> 4) & 0xF" in fs and "color(rp_output_remap_1)" in fs,
      "output remap through function constant 1")

# a pass with a geometry stage has no Metal path as a whole; tessellation does
plain = {s: {"m_PlayerSubPrograms": [[]]} for s in ms.STAGES}
plain["progVertex"]["m_PlayerSubPrograms"] = [[{"m_GpuProgramType": ub.DX11_VS[0]}]]
plain["progFragment"]["m_PlayerSubPrograms"] = [[{"m_GpuProgramType": ub.DX11_PS[0]}]]
check(not ms._no_metal_path(plain) and not ms._tessellated(plain), "vertex + fragment pass converts")
tess = {s: dict(v) for s, v in plain.items()}
tess["progHull"] = {"m_PlayerSubPrograms": [[{"m_GpuProgramType": ub.DX11_HS}]]}
tess["progDomain"] = {"m_PlayerSubPrograms": [[{"m_GpuProgramType": ub.DX11_DS}]]}
check(not ms._no_metal_path(tess) and ms._tessellated(tess), "tessellation pass converts (merged)")
geo = {s: dict(v) for s, v in plain.items()}
geo["progGeometry"] = {"m_PlayerSubPrograms": [[{"m_GpuProgramType": ub.DX11_GS[1]}]]}
check(ms._no_metal_path(geo), "geometry pass is dropped whole")

# tessellation variants pair up when they agree on the keywords both stages know:
# keyword 7 is only the domain's, so vertex variant {1} pairs with domain {1} and {1, 7}
def _sp(kw):
    return {"m_KeywordIndices": kw, "m_BlobIndex": 0}
tp = {"progVertex": ([1], [[], [1]]), "progHull": ([1], [[], [1]]), "progDomain": ([1, 7], [[1], [1, 7], [7]])}
tp = {s: {"m_SerializedKeywordStateMask": mask, "m_PlayerSubPrograms": [[_sp(k) for k in kws]],
          "m_ParameterBlobIndices": [[0] * len(kws)], "m_CommonParameters": None} for s, (mask, kws) in tp.items()}
_orig = ub.params_from_tree
ub.params_from_tree = lambda tree, names: ub.Params([], [])
combos = ms._tess_combos(tp, {}, [])
ub.params_from_tree = _orig
got = sorted((sorted(v[0]), sorted(h[0]), sorted(d[0])) for v, h, d in combos)
check(got == [([], [], [7]), ([1], [1], [1]), ([1], [1], [1, 7])], f"tessellation variant pairing: {got}")

# the tessellation words of the Metal program header, and HLSLcc's scalar control point swizzle
code = ub.metal_code("x", tess=(2, 1, 64, 10, 3))
check(struct.unpack_from("<10I", code)[4:10] == (2, 1, 64, 10, 3, 37), "tessellation header words")
cp = ("struct Mtl_ControlPointIn\n{\n    float4 A [[ attribute(5) ]] ;\n    uint ID [[ attribute(6) ]] ;\n};\n"
      "x = input.cp[0].ID.x + input.cp[1].A.x; y = input.cp[2].ID.xy;")
fixed = ms._scalar_control_points(cp)
check("input.cp[0].ID + input.cp[1].A.x" in fixed and "cp[2].ID.xy" in fixed, "scalar control point swizzle: " + fixed)

# a compute shader whose kernels were stripped still gets a Metal variant naming them
class _NoTranslator:
    def run(self, blobs):
        assert not blobs
        return []


stripped = {"m_Name": "ClearDebugBuffer", "variants": [
    {"targetRenderer": ms.RENDERER_D3D11, "targetLevel": 0, "constantBuffers": [], "resourcesResolved": False,
     "kernels": [{"name": "clearMain", "uniqueVariants": [], "variantIndices": [], "globalKeywords": [],
                  "localKeywords": [], "dynamicKeywords": []}]}]}
(nt, _), = ms.convert_compute([stripped], _NoTranslator())
mv = [v for v in (nt or {}).get("variants", []) if v["targetRenderer"] == ms.RENDERER_METAL]
check(len(mv) == 1 and [k["name"] for k in mv[0]["kernels"]] == ["clearMain"], "stripped kernel listed for Metal")

# HDRP's stencil reads: D3D11's .y is Metal's .x (a stencil view's first channel)
st = ("u_xlati1 = int(_StencilTexture.read(u_xlatu0.xy, u_xlatu0.w, u_xlatu0.w).y);\n"
      "u_xlatu2 = _StencilTexture.read(uint2(f(a), g(b))).yx; v = _DepthTexture.read(c).y;")
st = ms.unity_conventions(st, "cs")
check(".read(u_xlatu0.xy, u_xlatu0.w, u_xlatu0.w).x)" in st and "g(b))).xx" in st and "_DepthTexture.read(c).y" in st,
      "stencil read from the first channel, other textures untouched: " + st)

if "--metal" in sys.argv:
    tool = os.path.join(os.environ.get("SYBERIA_TOOLS", ""), "metal_check")
    probe = out.replace("fragment float4 xlatMtlMain", "fragment float4 xlatMtlMain") + "\n" + "".join(
        f"static_assert(__builtin_offsetof(FGlobals_Type, {k}) == {v}, \"{k}\");\n" for k, v in EXPECT.items())
    probe = "#include <metal_stdlib>\n" + probe if "metal_stdlib" not in probe else probe
    r = subprocess.run([tool, "-b"], input=struct.pack("<I", len(probe.encode())) + probe.encode(),
                       capture_output=True, text=False)
    res = r.stdout.decode()
    check(res.startswith("ok"), "Metal compiles the rebuilt struct at D3D11 offsets: " + res[:400])

print("shader converter checks:", "FAIL" if fails else "ok")
sys.exit(1 if fails else 0)
