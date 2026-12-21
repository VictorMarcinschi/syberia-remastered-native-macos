// Differential test of C++ exceptions: every case in eh_cases.cpp runs natively
// and translated (Windows x64 DLL -> C/C++ -> arm64); results must match.
#include "../runtime/rc_runtime.h"
#include <cstdio>
#include <cstdlib>
#include <cstring>

extern "C" {
extern const u32 rc_export_count;
extern const char *const rc_export_name[];
extern const u32 rc_export_rva[];
}

typedef int64_t i64;
struct Il2CppExceptionWrapper {
    void *ex;
    Il2CppExceptionWrapper(void *e) : ex(e) {}
};

// Native side of the import: throw from host code.
extern "C" void host_raise(void *ex) { throw Il2CppExceptionWrapper(ex); }
// Guest side: same, through the import table.
static void guest_host_raise(Ctx *c) { throw Il2CppExceptionWrapper((void *)(uintptr_t)c->r[1]); }

#define CASES X(t_eh_basic) X(t_eh_cleanup) X(t_eh_rethrow) X(t_eh_nested_in_catch) \
              X(t_eh_throw_from_catch) X(t_eh_wrapper) X(t_eh_loop) X(t_eh_escape)
#define X(n) extern "C" i64 n(i64, i64);
CASES
#undef X

static u32 rva_of(const char *name) {
    for (u32 i = 0; i < rc_export_count; i++)
        if (!strcmp(rc_export_name[i], name)) return rc_export_rva[i];
    fprintf(stderr, "no export %s\n", name);
    exit(2);
}

// The guest's callee-saved registers must survive a translated call, also one
// an exception escapes (the host catches it, as Unity does for Awake/Update).
static const int kSaved[8] = { 3, 5, 6, 7, 12, 13, 14, 15 };
static void mark_saved(Ctx *c) {
    for (int i = 0; i < 8; i++) c->r[kSaved[i]] = 0x5a00000000000000ull + (u64)kSaved[i];
    for (int i = 6; i < 16; i++) { X128 v; v.q[0] = 0xa500000000000000ull + (u64)i; v.q[1] = (u64)i; c->x[i] = v; }
}
static bool saved_intact(Ctx *c) {
    for (int i = 0; i < 8; i++) if (c->r[kSaved[i]] != 0x5a00000000000000ull + (u64)kSaved[i]) return false;
    for (int i = 6; i < 16; i++) if (c->x[i].q[0] != 0xa500000000000000ull + (u64)i || c->x[i].q[1] != (u64)i) return false;
    return true;
}
static int g_clobbered;

// Result of a call: its value, or the exception that escaped.
static i64 outcome(i64 (*nat)(i64, i64), u32 rva, i64 a, i64 b, bool translated) {
    Ctx *c = rc_thread_ctx();
    struct Check { Ctx *c; bool on; ~Check() { if (on && !saved_intact(c)) g_clobbered++; } } check{ c, translated };
    if (translated) mark_saved(c);
    try {
        if (!translated) return nat(a, b);
        u64 ia[4] = { (u64)a, (u64)b, 0, 0 };
        X128 xr;
        return (i64)rc_invoke(rva, ia, nullptr, &xr);
    } catch (Il2CppExceptionWrapper &w) {
        return 0x4000000000000000ll ^ (i64)w.ex;
    } catch (...) {
        return 0x2000000000000000ll;   // some other C++ exception
    }
}

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s eh_cases.dll\n", argv[0]); return 2; }
    if (rc_load_image(argv[1])) return 1;
    rc_eh_bind_imports();   // DLLs that import _CxxThrowException (this one links it statically)
    if (!rc_bind_import_any("host_raise", guest_host_raise)) { fprintf(stderr, "no host_raise import\n"); return 1; }
    Ctx *c = rc_thread_ctx();
    struct { const char *name; i64 (*fn)(i64, i64); } cases[] = {
#define X(n) { #n, n },
        CASES
#undef X
    };
    int runs = 0, fails = 0;
    for (auto &k : cases) {
        u32 rva = rva_of(k.name);
        for (i64 a = 0; a < 64; a++)
            for (i64 b = -3; b < 13; b += 5) {
                u64 sp0 = c->r[4];
                i64 want = outcome(k.fn, rva, a, b, false), got = outcome(k.fn, rva, a, b, true);
                runs++;
                if (getenv("RC_EH_VERBOSE") && b == 2 && a < 8)
                    printf("  %-22s a=%lld -> %#llx\n", k.name, (long long)a, (unsigned long long)got);
                if (want != got || c->r[4] != sp0) {
                    if (fails++ < 30)
                        fprintf(stderr, "FAIL %s(%lld,%lld): native=%#llx translated=%#llx%s\n", k.name, (long long)a,
                                (long long)b, (unsigned long long)want, (unsigned long long)got,
                                c->r[4] != sp0 ? " (guest rsp not restored)" : "");
                }
            }
    }
    printf("%d comparisons, %d mismatches\n", runs, fails);
    if (g_clobbered) fprintf(stderr, "FAIL: %d translated calls left guest callee-saved registers changed\n", g_clobbered);
    return fails != 0 || g_clobbered != 0;
}
