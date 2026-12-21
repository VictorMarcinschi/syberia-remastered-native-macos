// Driver for HLSLcc: DX bytecode (DXBC, shader model 4/5) -> Metal source.
//
//   hlslcc_tool [-f flags] file.dxbc...      one JSON object per line
//   hlslcc_tool -s ...                           same, reading paths from stdin
//   hlslcc_tool -b ...                           programs on stdin, each a u32 length
//                                                then the bytes; "file" is the index
//
// For each input it prints {"file", "ok", "source", "events"[, "error"]}:
// "events" lists HLSLcc's reflection callbacks in the order they came (constant
// buffers and their members, texture/buffer/sampler bindings, vertex inputs,
// thread group size, fragment outputs), which tools/shaders/metal_shaders.py
// turns into Unity's parameter tables. metal_check.m compiles the results.
// Our code; HLSLcc is fetched and built by build_hlslcc.sh.
#include "hlslcc.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

static std::string esc(const std::string &s) {
    std::string o;
    o.reserve(s.size() + 16);
    for (unsigned char c : s) {
        switch (c) {
        case '"': o += "\\\""; break;
        case '\\': o += "\\\\"; break;
        case '\n': o += "\\n"; break;
        case '\r': o += "\\r"; break;
        case '\t': o += "\\t"; break;
        default:
            if (c < 0x20) { char b[8]; snprintf(b, sizeof b, "\\u%04x", c); o += b; }
            else o += (char)c;
        }
    }
    return o;
}

struct Collect : HLSLccReflection {
    std::ostringstream ev;
    std::string diag;
    bool first = true;
    void sep() { if (!first) ev << ","; first = false; }
    void OnDiagnostics(const std::string &error, int line, bool isError) override {
        diag += (isError ? "error: " : "warning: ") + error + "\n";
    }
    void OnInputBinding(const std::string &name, int bindIndex) override {
        sep(); ev << "{\"e\":\"input\",\"name\":\"" << esc(name) << "\",\"index\":" << bindIndex << "}";
    }
    bool OnConstantBuffer(const std::string &name, size_t bufferSize, size_t memberCount) override {
        sep(); ev << "{\"e\":\"cbuffer\",\"name\":\"" << esc(name) << "\",\"size\":" << bufferSize << ",\"members\":" << memberCount << "}";
        return true;
    }
    bool OnConstant(const std::string &name, int bindIndex, SHADER_VARIABLE_TYPE cType, int rows, int cols, bool isMatrix,
                    int arraySize, bool isUsed) override {
        sep();
        ev << "{\"e\":\"const\",\"name\":\"" << esc(name) << "\",\"offset\":" << bindIndex << ",\"type\":" << (int)cType
           << ",\"rows\":" << rows << ",\"cols\":" << cols << ",\"matrix\":" << (isMatrix ? 1 : 0) << ",\"array\":" << arraySize
           << ",\"used\":" << (isUsed ? 1 : 0) << "}";
        return true;
    }
    void OnConstantBufferBinding(const std::string &name, int bindIndex) override {
        sep(); ev << "{\"e\":\"cbbind\",\"name\":\"" << esc(name) << "\",\"index\":" << bindIndex << "}";
    }
    void OnTextureBinding(const std::string &name, int bindIndex, int samplerIndex, bool multisampled, HLSLCC_TEX_DIMENSION dim,
                          bool isUAV) override {
        sep();
        ev << "{\"e\":\"texture\",\"name\":\"" << esc(name) << "\",\"index\":" << bindIndex << ",\"sampler\":" << samplerIndex
           << ",\"ms\":" << (multisampled ? 1 : 0) << ",\"dim\":" << (int)dim << ",\"uav\":" << (isUAV ? 1 : 0) << "}";
    }
    void OnBufferBinding(const std::string &name, int bindIndex, bool isUAV) override {
        sep(); ev << "{\"e\":\"buffer\",\"name\":\"" << esc(name) << "\",\"index\":" << bindIndex << ",\"uav\":" << (isUAV ? 1 : 0) << "}";
    }
    void OnThreadGroupSize(unsigned int x, unsigned int y, unsigned int z) override {
        sep(); ev << "{\"e\":\"threads\",\"x\":" << x << ",\"y\":" << y << ",\"z\":" << z << "}";
    }
    void OnTessellationInfo(uint32_t a, uint32_t b, uint32_t c, uint32_t d) override {
        sep(); ev << "{\"e\":\"tess\",\"partition\":" << a << ",\"winding\":" << b << ",\"maxfactor\":" << c << ",\"patches\":" << d << "}";
    }
    void OnTessellationKernelInfo(uint32_t n) override {
        sep(); ev << "{\"e\":\"tesskernel\",\"buffers\":" << n << "}";
    }
    void OnVertexProgramOutput(const std::string &name, const std::string &semantic, int semanticIndex) override {
        sep();
        ev << "{\"e\":\"vsout\",\"name\":\"" << esc(name) << "\",\"semantic\":\"" << esc(semantic) << "\",\"index\":" << semanticIndex << "}";
    }
    void OnBuiltinOutput(SPECIAL_NAME name) override {
        sep(); ev << "{\"e\":\"builtin\",\"name\":" << (int)name << "}";
    }
    void OnFragmentOutputDeclaration(int numComponents, int outputIndex) override {
        sep(); ev << "{\"e\":\"fsout\",\"components\":" << numComponents << ",\"index\":" << outputIndex << "}";
    }
    void OnStorageImage(int bindIndex, unsigned int access) override {
        sep(); ev << "{\"e\":\"image\",\"index\":" << bindIndex << ",\"access\":" << access << "}";
    }
};

static bool read_file(const std::string &p, std::string &out) {
    std::ifstream f(p, std::ios::binary);
    if (!f) return false;
    std::ostringstream ss; ss << f.rdbuf(); out = ss.str();
    return true;
}

// One translation, printed as a JSON line. HLSLcc reports some unsupported
// constructs only as error diagnostics and still returns success: count those
// as failures.
static bool translate(const std::string &name, const std::string &dxbc, unsigned flags) {
    GlExtensions ext = {};
    GLSLCrossDependencyData deps;
    HLSLccSamplerPrecisionInfo prec;
    Collect r;
    GLSLShader out;
    int ok = TranslateHLSLFromMem(dxbc.data(), flags, LANG_METAL, &ext, &deps, prec, r, &out);
    if (r.diag.find("error: ") != std::string::npos) ok = 0;
    std::cout << "{\"file\":\"" << esc(name) << "\",\"ok\":" << (ok ? "true" : "false");
    if (!r.diag.empty()) std::cout << ",\"error\":\"" << esc(r.diag) << "\"";
    if (ok) std::cout << ",\"source\":\"" << esc(out.sourceCode) << "\"";
    std::cout << ",\"events\":[" << r.ev.str() << "]}\n";
    std::cout.flush();
    return ok != 0;
}

int main(int argc, char **argv) {
    unsigned int flags = 0;
    bool from_stdin = false, binary = false;
    std::vector<std::string> files;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "-f") && i + 1 < argc) flags = (unsigned)strtoul(argv[++i], nullptr, 0);
        else if (!strcmp(argv[i], "-s")) from_stdin = true;
        else if (!strcmp(argv[i], "-b")) binary = true;
        else files.push_back(argv[i]);
    }
    int bad = 0;
    if (binary) {
        std::ios::sync_with_stdio(false);
        for (unsigned long index = 0;; index++) {
            uint32_t n;
            if (fread(&n, 4, 1, stdin) != 1) break;
            std::string dxbc(n, '\0');
            if (n && fread(&dxbc[0], 1, n, stdin) != n) { fprintf(stderr, "truncated input\n"); return 2; }
            if (!translate(std::to_string(index), dxbc, flags)) bad++;
        }
        return bad ? 1 : 0;
    }
    if (from_stdin) { std::string l; while (std::getline(std::cin, l)) if (!l.empty()) files.push_back(l); }
    if (files.empty()) { fprintf(stderr, "usage: %s [-f flags] [-s | -b] file.dxbc...\n", argv[0]); return 2; }
    for (const auto &path : files) {
        std::string dxbc;
        if (!read_file(path, dxbc)) { std::cout << "{\"file\":\"" << esc(path) << "\",\"ok\":false,\"error\":\"cannot read\"}\n"; bad++; continue; }
        if (!translate(path, dxbc, flags)) bad++;
    }
    return bad ? 1 : 0;
}
