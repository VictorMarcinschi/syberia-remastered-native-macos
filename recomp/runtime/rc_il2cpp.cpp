// Host side of il2cpp_codegen_register for translated game code (ABI bridge,
// host -> guest). Built against Unity's libil2cpp headers with the runtime's
// own flags (tools/build_bridge_native.sh), so the structure layouts are the
// runtime's.
//
// The game's code registration (in the mapped Windows image) holds pointers to
// x86-64 code that the native runtime calls directly. Before the native
// runtime sees the tables, every such pointer is replaced by a host-callable
// trampoline (rc_tramp.c):
//   invokers                      Runtime::Invoke -> invoker(methodPtr, method, obj, args, ret)
//   module initializers           MetadataCache, on image load
//   interop marshal/cleanup/CCW   struct marshaling, COM wrappers
// Method pointers stay guest addresses: only translated code calls them (the
// invokers receive them and call them as guest code).
// Not converted: reverse P/Invoke wrappers and delegate P/Invoke wrappers.
// Native code calls those with arbitrary C signatures (floats included), so
// they need per-signature thunks.
#include "il2cpp-config.h"
#include "il2cpp-class-internals.h"
#include "il2cpp-pinvoke-support.h"
#include "codegen/il2cpp-codegen.h"
#include "il2cpp-api.h"
#include "il2cpp-object-internals.h"
#include "rc_resolution.h"
#include <CoreGraphics/CoreGraphics.h>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

extern "C" uint64_t rc_tramp_for(uint64_t guest);
extern "C" uint32_t rc_tramp_used(void);
extern "C" uint64_t rc_call_guest(uint64_t target, int n, const uint64_t *args);
extern "C" uint8_t *g_img;
extern "C" const uint32_t rc_codegen_registration_rva;   // table.c, from the translator

template <class T> static void to_host(const T &field) {
    T *f = const_cast<T *>(&field);
    *f = (T)(uintptr_t)rc_tramp_for((uint64_t)(uintptr_t)*f);
}

extern "C" void rc_il2cpp_codegen_register(const Il2CppCodeRegistration *cr, const Il2CppMetadataRegistration *mr,
                                           const Il2CppCodeGenOptions *opts) {
    for (uint32_t i = 0; i < cr->invokerPointersCount; i++)
        to_host(cr->invokerPointers[i]);
    for (uint32_t i = 0; i < cr->interopDataCount; i++) {
        const Il2CppInteropData &d = cr->interopData[i];
        to_host(d.pinvokeMarshalToNativeFunction);
        to_host(d.pinvokeMarshalFromNativeFunction);
        to_host(d.pinvokeMarshalCleanupFunction);
        to_host(d.createCCWFunction);
    }
    for (uint32_t i = 0; i < cr->codeGenModulesCount; i++)
        to_host(cr->codeGenModules[i]->moduleInitializer);
    if (getenv("RC_VERBOSE"))
        fprintf(stderr, "recomp: code registration: %u invokers, %u interop entries, %u modules -> %u trampolines\n",
                cr->invokerPointersCount, cr->interopDataCount, cr->codeGenModulesCount, rc_tramp_used());
    il2cpp_codegen_register(cr, mr, opts);
}

// Runtime::Init calls the generated code's registration function through this
// pointer (generated Il2CppCodeRegistration.cpp defines it in a normal build).
// Here the generated code is the translated game: run its own
// s_Il2CppCodegenRegistration(), which calls il2cpp_codegen_register, which the
// bridge routes to rc_il2cpp_codegen_register above.
static void rc_codegen_registration() {
    if (!rc_codegen_registration_rva) {
        fprintf(stderr, "recomp: the game's code registration function was not found (recomp/bridge.py)\n");
        abort();
    }
    rc_call_guest((uint64_t)(uintptr_t)(g_img + rc_codegen_registration_rva), 0, nullptr);
}
typedef void (*CodegenRegistrationFunction)();
extern CodegenRegistrationFunction g_CodegenRegistration;   // as vm/Runtime.cpp declares it
CodegenRegistrationFunction g_CodegenRegistration = rc_codegen_registration;

// ---- internal calls ---------------------------------------------------------
// Translated code resolves icalls by name and calls the result with the
// Windows convention. The bridge routes il2cpp_codegen_resolve_icall here:
// the native resolver finds the arm64 function (registered by UnityPlayer or
// the runtime), and translated code gets a host stub that runs the typed
// thunk for that icall's signature (rc_icalls.c, from recomp/icalls.py).
struct Ctx;
typedef void (*rc_icall_thunk)(Ctx *c, void *fn);
struct rc_icall_row { const char *name; rc_icall_thunk thunk; };
extern "C" const unsigned rc_icall_count;
extern "C" const rc_icall_row rc_icall_table[];
extern "C" uint64_t rc_host_stub(rc_icall_thunk fn, void *data);

static void rc_icall_missing(Ctx *, void *name) {
    fprintf(stderr, "recomp: internal call %s has no thunk (rerun boot_game --icalls and recomp/icalls.py)\n",
            (const char *)name);
    abort();
}

// Outer/Inner -> Outer.Inner, List`1<T> -> List<T> (as recomp/icalls.py keys the table)
static std::string rc_icall_key(const char *name) {
    std::string k;
    for (const char *p = name; *p; p++) {
        if (*p == '`') { while (p[1] >= '0' && p[1] <= '9') p++; continue; }
        k += *p == '/' ? '.' : *p;
    }
    return k;
}

static rc_icall_thunk rc_icall_find(const char *name) {
    std::string k = rc_icall_key(name);
    unsigned lo = 0, hi = rc_icall_count;
    while (lo < hi) {
        unsigned mid = (lo + hi) / 2;
        int d = strcmp(rc_icall_table[mid].name, k.c_str());
        if (d == 0) return rc_icall_table[mid].thunk;
        if (d < 0) lo = mid + 1; else hi = mid;
    }
    return nullptr;
}

// ---- icall tracing (debugging) --------------------------------------------------
// RC_TRACE_ICALLS=part[,part...] logs every call of the internal calls whose
// name contains a part: the arguments as passed (Windows x64: rcx rdx r8 r9,
// then the stack), what Vector4/Color/Quaternion references point at before
// and after the call, strings, and the result. A part starting with ! names a
// static method (no this in rcx).
struct RcCtxView { uint64_t r[16]; struct { uint64_t lo, hi; } x[16]; };
struct RcTrace { const char *name; rc_icall_thunk thunk; void *fn; bool is_static; std::vector<std::string> params; };

static void rc_trace_arg(char *buf, size_t n, const std::string &t, uint64_t v, double fx) {
    if (t == "System.Single") snprintf(buf, n, "%g", fx);
    else if (t == "System.String" && v) {
        int len = *(int32_t *)(v + 16); const uint16_t *ch = (const uint16_t *)(v + 20);
        std::string u; for (int i = 0; i < len && i < 80; i++) u += ch[i] < 128 ? (char)ch[i] : '?';
        snprintf(buf, n, "\"%s\"", u.c_str());
    } else if (t.size() > 1 && t.back() == '&' && v &&
               (t.find("Vector4") != std::string::npos || t.find("Color") != std::string::npos ||
                t.find("Quaternion") != std::string::npos || t.find("Vector3") != std::string::npos)) {
        const float *f = (const float *)v;
        snprintf(buf, n, "(%g %g %g %g)", f[0], f[1], f[2], t.find("Vector3") != std::string::npos ? 0.0f : f[3]);
    } else snprintf(buf, n, "%#llx", (unsigned long long)v);
}

static void rc_trace_print(RcTrace *t, Ctx *c, bool after) {
    RcCtxView *v = (RcCtxView *)c;
    static const int regs[4] = {1, 2, 8, 9};
    std::string line = std::string("icall ") + (after ? "<- " : "-> ") + t->name + " ";
    int pos = t->is_static ? 0 : 1;
    char buf[256];
    if (!t->is_static && !after) { snprintf(buf, sizeof buf, "this=%#llx ", (unsigned long long)v->r[1]); line += buf; }
    for (size_t i = 0; i < t->params.size(); i++, pos++) {
        uint64_t a = pos < 4 ? v->r[regs[pos]] : *(uint64_t *)(v->r[4] + 0x28 + 8 * (pos - 4) - (after ? 8 : 0));
        double fx = 0;
        if (pos < 4) { float f; memcpy(&f, &v->x[pos].lo, 4); fx = f; } else { float f; memcpy(&f, &a, 4); fx = f; }
        if (after && !(t->params[i].size() > 1 && t->params[i].back() == '&')) continue;
        rc_trace_arg(buf, sizeof buf, t->params[i], a, fx);
        line += buf; line += ' ';
    }
    if (after) { float f; memcpy(&f, &v->x[0].lo, 4); snprintf(buf, sizeof buf, "= %#llx / %g", (unsigned long long)v->r[0], f); line += buf; }
    fprintf(stderr, "%s\n", line.c_str());
}

static void rc_trace_stub(Ctx *c, void *data) {
    RcTrace *t = (RcTrace *)data;
    RcCtxView *v = (RcCtxView *)c;
    uint64_t saved[4] = {v->r[1], v->r[2], v->r[8], v->r[9]};
    rc_trace_print(t, c, false);
    t->thunk(c, t->fn);
    uint64_t res[4] = {v->r[1], v->r[2], v->r[8], v->r[9]};
    v->r[1] = saved[0]; v->r[2] = saved[1]; v->r[8] = saved[2]; v->r[9] = saved[3];
    rc_trace_print(t, c, true);
    v->r[1] = res[0]; v->r[2] = res[1]; v->r[8] = res[2]; v->r[9] = res[3];
}

static RcTrace *rc_trace_for(const char *name, rc_icall_thunk thunk, void *fn) {
    const char *spec = getenv("RC_TRACE_ICALLS");
    if (!spec || !*spec) return nullptr;
    std::string all(spec);
    size_t at = 0;
    while (at <= all.size()) {
        size_t end = all.find(',', at); if (end == std::string::npos) end = all.size();
        std::string part = all.substr(at, end - at);
        bool st = !part.empty() && part[0] == '!';
        if (st) part.erase(0, 1);
        if (!part.empty() && strstr(name, part.c_str())) {
            RcTrace *t = new RcTrace{strdup(name), thunk, fn, st, {}};
            const char *a = strchr(name, '('), *b = strrchr(name, ')');
            if (a && b && b > a + 1) {
                std::string ps(a + 1, b);
                size_t q = 0;
                while (q <= ps.size()) { size_t e = ps.find(',', q); if (e == std::string::npos) e = ps.size(); t->params.push_back(ps.substr(q, e - q)); q = e + 1; }
            }
            return t;
        }
        at = end + 1;
    }
    return nullptr;
}

// ---- Screen.resolutions and Screen.currentResolution ------------------------------
// The game keeps only the 16:10, 16:9 and 21:9 entries of Screen.resolutions.
// After the intro it looks there for the resolution in its settings, then for
// the current one. Only when neither is there does it set one, the first entry,
// without checking that there is a first entry. Three things are put right:
// - The built-in screen of a MacBook with a notch has none of those ratios. The
//   list gets one more entry, the largest 16:10 resolution inside the screen's
//   size in points (1728x1117 -> 1728x1080, about the area below the notch).
//   Without it, and with no Retina resolutions in the list, startup died on an
//   IndexOutOfRangeException and the picture stayed black after the intro.
// - Fullscreen, Unity's Mac player always starts at the screen's own resolution.
//   The game trusts it to start at the one it stored, as on Windows, so a
//   resolution chosen in the settings was lost with the next start. It is set
//   when the game reads the list that first time, and again if it doesn't
//   stick: the player sometimes drops a request, probably when its window
//   reports a new size before the request is carried out.
// - With Retina support (tools/shaders/convert_assets.py) the screen's own
//   resolution has four times the pixels of its size in points: on an M1 Pro the
//   menu draws 13 frames a second at 3456x2160. That is for the player to
//   choose, so with nothing in the settings the size in points is set. Until
//   then it is the current resolution too, which the game finds in the list.
//   It also goes in the settings: the game takes back a choice that isn't
//   confirmed by setting the one in its settings, or with none there the
//   current one, which is the choice itself.
typedef Il2CppArray *(*rc_resolutions_fn)();
typedef void (*rc_current_resolution_fn)(RcResolution *);
static rc_resolutions_fn rc_unity_resolutions;
static rc_current_resolution_fn rc_unity_current_resolution;
typedef int32_t (*rc_screen_int_fn)();
typedef void (*rc_set_resolution_fn)(int32_t w, int32_t h, int32_t mode, void *rate);
static rc_screen_int_fn rc_unity_width;
static rc_set_resolution_fn rc_unity_set_resolution;
static bool rc_resolutions_read;   // by the game
enum { RC_WINDOWED = 3 };          // UnityEngine.FullScreenMode
static struct { RcResolution r; int tries; std::chrono::steady_clock::time_point last; } rc_start;   // tries: left

static RcResolution *rc_resolution_items(Il2CppArray *list) {
    return (RcResolution *)il2cpp_array_addr_with_size(list, sizeof(RcResolution), 0);
}

static Il2CppArray *rc_resolution_list() {
    Il2CppArray *list = rc_unity_resolutions();
    if (!list) return list;
    size_t n = list->max_length, at;
    RcResolution add;
    if (!rc_resolution_to_add(rc_resolution_items(list), n, &add, &at)) return list;
    Il2CppArray *out = il2cpp_array_new_specific(list->klass, n + 1);
    const RcResolution *in = rc_resolution_items(list);
    RcResolution *to = rc_resolution_items(out);
    memcpy(to, in, at * sizeof(RcResolution));
    to[at] = add;
    memcpy(to + at + 1, in + at, (n - at) * sizeof(RcResolution));
    return out;
}

static const RcResolution *rc_resolution_find(Il2CppArray *list, int32_t w, int32_t h) {
    for (size_t i = 0; list && i < list->max_length; i++) {
        const RcResolution *r = rc_resolution_items(list) + i;
        if (r->width == w && r->height == h) return r;
    }
    return nullptr;
}

// The entry for the screen's size in points.
static const RcResolution *rc_resolution_points(Il2CppArray *list) {
    CGSize points = CGDisplayBounds(CGMainDisplayID()).size;
    int32_t w, h;
    if (!rc_resolution_start((int32_t)points.width, (int32_t)points.height, &w, &h)) return nullptr;
    return rc_resolution_find(list, w, h);
}

// The resolution in the game's settings (GameSettings.m_loaded).
struct RcSavedResolution {
    Il2CppObject *settings = nullptr;
    FieldInfo *field[4] = {};   // as in RcResolution

    RcSavedResolution() {
        static const char *const names[4] = {"m_resolutionWidth", "m_resolutionHeight", "m_refreshRateNumerator", "m_refreshRateDenominator"};
        size_t n = 0;
        const Il2CppAssembly **as = il2cpp_domain_get_assemblies(il2cpp_domain_get(), &n);
        for (size_t i = 0; i < n; i++) {
            const Il2CppImage *image = il2cpp_assembly_get_image(as[i]);
            if (strcmp(il2cpp_image_get_name(image), "Virtuallyz.Syberia.Core.dll")) continue;
            Il2CppClass *k = il2cpp_class_from_name(image, "Virtuallyz.Syberia.Core.Settings", "GameSettings");
            FieldInfo *loaded = k ? il2cpp_class_get_field_from_name(k, "m_loaded") : nullptr;
            bool all = loaded != nullptr;
            for (int f = 0; f < 4 && all; f++) all = (field[f] = il2cpp_class_get_field_from_name(k, names[f])) != nullptr;
            if (all) il2cpp_field_static_get_value(loaded, &settings);
        }
        if (!settings) fprintf(stderr, "recomp: warning: the game's settings are not loaded; a chosen resolution is not kept\n");
    }
    RcResolution get() const {
        RcResolution r = {};
        if (settings) {
            il2cpp_field_get_value(settings, field[0], &r.width);
            il2cpp_field_get_value(settings, field[1], &r.height);
        }
        return r;
    }
    void set(RcResolution r) const {
        if (!settings) return;
        void *v[4] = {&r.width, &r.height, &r.rate_num, &r.rate_den};
        for (int f = 0; f < 4; f++) il2cpp_field_set_value(settings, field[f], v[f]);
    }
};

static void rc_start_request() {
    int32_t mode = ((rc_screen_int_fn)il2cpp_codegen_resolve_icall("UnityEngine.Screen::get_fullScreenMode()"))();
    if (mode == RC_WINDOWED) { rc_start.tries = 0; return; }
    struct { uint32_t num, den; } rate = {rc_start.r.rate_num, rc_start.r.rate_den};   // UnityEngine.RefreshRate
    fprintf(stderr, "recomp: starting at %dx%d\n", rc_start.r.width, rc_start.r.height);
    rc_start.tries--;
    rc_start.last = std::chrono::steady_clock::now();
    rc_unity_set_resolution(rc_start.r.width, rc_start.r.height, mode, &rate);
}

static Il2CppArray *rc_screen_resolutions() {
    Il2CppArray *list = rc_resolution_list();
    if (rc_resolutions_read) return list;
    rc_resolutions_read = true;
    RcSavedResolution saved;
    RcResolution s = saved.get();
    const RcResolution *r = rc_resolution_find(list, s.width, s.height);
    if (!r) {
        r = rc_resolution_points(list);
        if (!r) return list;
        if (!s.width && !s.height) saved.set(*r);
    }
    rc_start.r = *r;
    rc_start.tries = 5;
    rc_start_request();
    return list;
}

// The game asks for the width all the time, from its main thread.
static int32_t rc_screen_width() {
    int32_t w = rc_unity_width();
    if (rc_start.tries > 0 && std::chrono::steady_clock::now() - rc_start.last > std::chrono::seconds(1)) {
        if (w == rc_start.r.width) rc_start.tries = 0;
        else rc_start_request();
    }
    return w;
}

static void rc_screen_set_resolution(int32_t w, int32_t h, int32_t mode, void *rate) {
    rc_start.tries = 0;   // the game chose one
    rc_unity_set_resolution(w, h, mode, rate);
}

static void rc_screen_current_resolution(RcResolution *r) {
    rc_unity_current_resolution(r);
    if (rc_resolutions_read) return;
    if (const RcResolution *points = rc_resolution_points(rc_resolution_list())) *r = *points;
}

static Il2CppMethodPointer rc_screen_icall(const char *name, Il2CppMethodPointer fn) {
    static const char set[] = "SetResolution_Injected(System.Int32,System.Int32,UnityEngine.FullScreenMode,UnityEngine.RefreshRate&)";
    if (!rc_unity_resolutions) {
        rc_unity_resolutions = (rc_resolutions_fn)il2cpp_codegen_resolve_icall("UnityEngine.Screen::get_resolutions()");
        rc_unity_set_resolution = (rc_set_resolution_fn)il2cpp_codegen_resolve_icall((std::string("UnityEngine.Screen::") + set).c_str());
    }
    if (!strcmp(name, "get_resolutions()")) return (Il2CppMethodPointer)rc_screen_resolutions;
    if (!strcmp(name, set)) return (Il2CppMethodPointer)rc_screen_set_resolution;
    if (!strcmp(name, "get_width()")) {
        rc_unity_width = (rc_screen_int_fn)fn;
        return (Il2CppMethodPointer)rc_screen_width;
    }
    if (!strcmp(name, "get_currentResolution_Injected(UnityEngine.Resolution&)")) {
        rc_unity_current_resolution = (rc_current_resolution_fn)fn;
        return (Il2CppMethodPointer)rc_screen_current_resolution;
    }
    return fn;
}

extern "C" uint64_t rc_codegen_resolve_icall(const char *name) {
    Il2CppMethodPointer fn = il2cpp_codegen_resolve_icall(name);   // raises MissingMethodException if unregistered
    if (!strncmp(name, "UnityEngine.Screen::", 20)) fn = rc_screen_icall(name + 20, fn);
    if (rc_icall_thunk t = rc_icall_find(name)) {
        if (RcTrace *tr = rc_trace_for(name, t, (void *)fn))
            return rc_host_stub(rc_trace_stub, tr);
        return rc_host_stub(t, (void *)fn);
    }
    return rc_host_stub(rc_icall_missing, (void *)strdup(name));
}

// ---- P/Invoke resolution ------------------------------------------------------
// PInvokeArguments.moduleName is a StringView<Il2CppNativeChar>: UTF-16 in the
// Windows build that generated the game code, UTF-8 in the native runtime.
// The rest of the record has the same layout on both. Translated code calls
// il2cpp_codegen_resolve (and PlatformInvoke::Resolve) through this, which
// converts the name; the converted names are kept, since the runtime caches
// libraries by name.
#include <mutex>
#include <unordered_map>

struct RcWinPInvokeArguments {
    const char16_t *moduleName;
    size_t moduleLength;
    const char *entryPoint;
    size_t entryLength;
    Il2CppCallConvention callingConvention;
    Il2CppCharSet charSet;
    int parameterSize;
    bool isNoMangle;
};

static const std::string &rc_module_utf8(const char16_t *s, size_t n) {
    static std::mutex lock;
    static std::unordered_map<const char16_t *, std::string> names;
    std::lock_guard<std::mutex> g(lock);
    auto it = names.find(s);
    if (it != names.end()) return it->second;
    std::string u;
    for (size_t i = 0; i < n; i++) {
        uint32_t ch = s[i];
        if (ch >= 0xD800 && ch < 0xDC00 && i + 1 < n && s[i + 1] >= 0xDC00 && s[i + 1] < 0xE000)
            ch = 0x10000 + ((ch - 0xD800) << 10) + (s[++i] - 0xDC00);
        if (ch < 0x80) u += (char)ch;
        else if (ch < 0x800) { u += (char)(0xC0 | ch >> 6); u += (char)(0x80 | (ch & 0x3F)); }
        else if (ch < 0x10000) { u += (char)(0xE0 | ch >> 12); u += (char)(0x80 | (ch >> 6 & 0x3F)); u += (char)(0x80 | (ch & 0x3F)); }
        else { u += (char)(0xF0 | ch >> 18); u += (char)(0x80 | (ch >> 12 & 0x3F)); u += (char)(0x80 | (ch >> 6 & 0x3F)); u += (char)(0x80 | (ch & 0x3F)); }
    }
    return names.emplace(s, std::move(u)).first->second;
}

// Windows system libraries (kernel32, ntdll, bcrypt...) get host shims, and
// plugins with a Mac build their native functions behind typed thunks
// (rc_pinvoke.c); everything else goes to the native resolver.
extern "C" uint64_t rc_pinvoke_system(const char *module, const char *entry);
extern "C" uint64_t rc_pinvoke_plugin(const char *module, const char *entry);

extern "C" Il2CppMethodPointer rc_codegen_resolve_pinvoke(const RcWinPInvokeArguments *a) {
    const std::string &mod = rc_module_utf8(a->moduleName, a->moduleLength);
    std::string entry(a->entryPoint, a->entryLength);
    if (uint64_t stub = rc_pinvoke_system(mod.c_str(), entry.c_str()))
        return (Il2CppMethodPointer)(uintptr_t)stub;
    if (uint64_t stub = rc_pinvoke_plugin(mod.c_str(), entry.c_str()))   // a plugin's Mac build
        return (Il2CppMethodPointer)(uintptr_t)stub;
    PInvokeArguments args = {il2cpp::utils::StringView<char>(mod.c_str(), mod.size()),
                             il2cpp::utils::StringView<char>(a->entryPoint, a->entryLength),
                             a->callingConvention, a->charSet, a->parameterSize, a->isNoMangle};
    return il2cpp_codegen_resolve(args);
}

// ---- loading by the player ----------------------------------------------------
// UnityPlayer opens Contents/Frameworks/GameAssembly.dylib and calls the
// il2cpp_* API; nothing calls into the recompiler first. So when the library
// is opened it maps the user's Windows image from beside itself
// (GameAssembly.dll next to GameAssembly.dylib; tools/make_app.sh links it
// there) or from $RC_GAME_DLL. Elsewhere (boot_game, tests) there is no such
// file and the host loads the image itself.
#include <dlfcn.h>
#include <sys/stat.h>
extern "C" int rc_load_image(const char *path);
extern "C" int rc_eh_bind_imports(void);
extern "C" int rc_win32_bind_imports(void);

__attribute__((constructor)) static void rc_autoload() {
    std::string path;
    if (const char *e = getenv("RC_GAME_DLL")) {
        path = e;
    } else {
        Dl_info info;
        if (!dladdr((const void *)&rc_autoload, &info) || !info.dli_fname) return;
        path = info.dli_fname;
        size_t dot = path.rfind('.'), slash = path.rfind('/');
        if (dot == std::string::npos || (slash != std::string::npos && dot < slash)) return;
        path = path.substr(0, dot) + ".dll";
    }
    struct stat st;
    if (stat(path.c_str(), &st) != 0) return;
    if (rc_load_image(path.c_str()) == 0) {
        int n = rc_eh_bind_imports();
        int w = rc_win32_bind_imports();
        if (getenv("RC_VERBOSE"))
            fprintf(stderr, "recomp: loaded %s (%d exception imports, %d Win32 imports bound)\n", path.c_str(), n, w);
    }
}
