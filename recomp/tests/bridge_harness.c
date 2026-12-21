// Differential test of guest -> host bridge thunks: translated callers call
// native callees through thunks generated from bridge_cases.json; results must
// match the all-native build.
#include "../runtime/rc_runtime.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern const u32 rc_export_count;
extern const char *const rc_export_name[];
extern const u32 rc_export_rva[];
typedef int64_t i64;

#define CASES X(t_br_ints) X(t_br_fp) X(t_br_mixed) X(t_br_fret) X(t_br_bool) X(t_br_void) X(t_br_many) \
              X(t_br_fstack) X(t_br_narrow) X(t_br_callback) X(t_br_roundtrip) \
              X(t_ic_v3) X(t_ic_v2) X(t_ic_span) X(t_ic_d3) X(t_ic_fmix) X(t_ic_out) X(t_ic_b2)
#define X(n) i64 n(i64, i64);
CASES
#undef X

// The translated side's icall resolver, as rc_il2cpp.cpp does it for the
// game: the native function behind a host stub that runs the generated thunk
// for the name (rc_icalls.c, from icall_cases.jsonl).
typedef void (*rc_icall_thunk)(Ctx *c, void *fn);
typedef struct { const char *name; rc_icall_thunk thunk; } rc_icall_row;
extern const unsigned rc_icall_count;
extern const rc_icall_row rc_icall_table[];
void *test_resolve_icall(const char *name);   // icall_callees.c, native
u64 rc_test_resolve_icall(const char *name) {
    char key[256]; size_t k = 0;   // Outer/Inner -> Outer.Inner
    for (const char *p = name; *p && k < sizeof key - 1; p++) key[k++] = *p == '/' ? '.' : *p;
    key[k] = 0;
    for (unsigned i = 0; i < rc_icall_count; i++)
        if (!strcmp(rc_icall_table[i].name, key)) return rc_host_stub(rc_icall_table[i].thunk, test_resolve_icall(name));
    fprintf(stderr, "no icall thunk for %s\n", name);
    exit(2);
}

static u32 rva_of(const char *name) {
    for (u32 i = 0; i < rc_export_count; i++)
        if (!strcmp(rc_export_name[i], name)) return rc_export_rva[i];
    fprintf(stderr, "no export %s\n", name);
    exit(2);
}

static u64 rng = 0x243f6a8885a308d3ull;
static u64 rnd(void) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return rng; }

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s bridge_cases.dll\n", argv[0]); return 2; }
    if (rc_load_image(argv[1])) return 1;
    Ctx *c = rc_thread_ctx();
    struct { const char *name; i64 (*fn)(i64, i64); } cases[] = {
#define X(n) { #n, n },
        CASES
#undef X
    };
    int runs = 0, fails = 0;
    for (size_t k = 0; k < sizeof cases / sizeof cases[0]; k++) {
        u32 rva = rva_of(cases[k].name);
        for (int it = 0; it < 2000; it++) {
            i64 a = it < 100 ? it - 50 : (i64)rnd(), b = it < 100 ? (it * 37) % 101 - 50 : (i64)rnd();
            if (it & 1) { a %= 100000; b %= 100000; }
            u64 ia[4] = { (u64)a, (u64)b, 0, 0 };
            X128 xr;
            u64 sp0 = c->r[4];
            i64 want = cases[k].fn(a, b), got = (i64)rc_invoke(rva, ia, NULL, &xr);
            runs++;
            if (want != got || c->r[4] != sp0) {
                if (fails++ < 30)
                    fprintf(stderr, "FAIL %s(%lld,%lld): native=%#llx translated=%#llx\n", cases[k].name,
                            (long long)a, (long long)b, (unsigned long long)want, (unsigned long long)got);
            }
        }
    }
    printf("%d comparisons, %d mismatches (%u host->guest trampolines, %u host stubs)\n", runs, fails, rc_tramp_used(),
           rc_host_stubs_used());
    return fails != 0;
}
