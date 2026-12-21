// Differential test: every test case is run natively (cases.c compiled for
// arm64) and through the translator (cases.c -> Windows x64 DLL -> C -> arm64).
// Results must match bit for bit.
#include "../runtime/rc_runtime.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

extern const u32 rc_export_count;
extern const char *const rc_export_name[];
extern const u32 rc_export_rva[];

typedef int64_t i64; typedef uint64_t u64_; typedef int32_t i32;
// Native versions (cases.c compiled for arm64).
#define X(name, kind) extern char name;
#include "case_list.h"
#undef X

enum { LL, UU, UL, II, L1, U1, DD, FF, DL, LD };
static const struct { const char *name; int kind; void *native; } cases[] = {
#define X(name, kind) { #name, kind, (void *)&name },
#include "case_list.h"
#undef X
};

static u32 rva_of(const char *name) {
    for (u32 i = 0; i < rc_export_count; i++)
        if (!strcmp(rc_export_name[i], name)) return rc_export_rva[i];
    fprintf(stderr, "no export %s\n", name);
    exit(2);
}

static u64 rng = 0x9e3779b97f4a7c15ull;
static u64 rnd(void) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return rng; }

static const i64 ints[] = { 0, 1, -1, 2, 3, 5, 7, 8, 13, 25, 31, 32, 33, 63, 64, 100, 127, 128, 255, 256, -128,
    -129, 1000, 12345, -99999, 0x7fffffff, (i64)0x80000000ull, 0xffffffff, 0x100000000ll, INT64_MAX, INT64_MIN,
    0x123456789abcdef0ll, -0x123456789abcdefll };
static const double dbls[] = { 0.0, -0.0, 1.0, -1.0, 0.5, 2.5, -3.75, 1e10, -1e-10, 1e300, 3.14159, 1e15, -1e16,
    123456.789, -0.1, 7.0 };
#define NI (int)(sizeof ints / sizeof ints[0])
#define ND (int)(sizeof dbls / sizeof dbls[0])

static int fails, runs;

static void check(const char *name, const char *args, u64 want, u64 got) {
    runs++;
    if (want != got) {
        if (fails < 40) fprintf(stderr, "FAIL %s(%s): native=%#llx translated=%#llx\n", name, args,
                                (unsigned long long)want, (unsigned long long)got);
        fails++;
    }
}

static void run_case(int k) {
    const char *name = cases[k].name;
    u32 rva = rva_of(name);
    void *nf = cases[k].native;
    char buf[128];
    int kind = cases[k].kind;
    int n2 = (kind == L1 || kind == U1 || kind == DL) ? 1 : 2;
    for (int it = 0; it < 3000; it++) {
        i64 a, b; double da, db;
        if (it < NI * NI) { a = ints[it % NI]; b = ints[(it / NI) % NI]; }
        else { a = (i64)rnd(); b = (i64)rnd(); if (it & 1) { a %= 1000; b %= 1000; } }
        da = dbls[it % ND]; db = dbls[(it / ND) % ND];
        if (it >= ND * ND) { da = (double)(s64)(rnd() % 2000000) / 1000.0 - 1000.0; db = (double)(s64)(rnd() % 2000000) / 977.0 - 1000.0; }
        if (n2 == 1 && it >= NI && it < NI * NI) continue;
        u64 ia[4] = { (u64)a, (u64)b, 0, 0 };
        X128 xa[4] = { {{0}}, {{0}}, {{0}}, {{0}} }, xr;
        u64 want = 0, got = 0;
        switch (kind) {
        case LL: want = (u64)((i64 (*)(i64, i64))nf)(a, b); got = rc_invoke(rva, ia, xa, &xr); break;
        case UU: want = ((u64 (*)(u64, u64))nf)((u64)a, (u64)b); got = rc_invoke(rva, ia, xa, &xr); break;
        case UL: want = (u64)((i64 (*)(u64, u64))nf)((u64)a, (u64)b); got = rc_invoke(rva, ia, xa, &xr); break;
        case II: want = (u32)((i32 (*)(i32, i32))nf)((i32)a, (i32)b); got = (u32)rc_invoke(rva, ia, xa, &xr); break;
        case L1: want = (u64)((i64 (*)(i64))nf)(a); got = rc_invoke(rva, ia, xa, &xr); break;
        case U1: want = (u64)((i64 (*)(u64))nf)((u64)a); got = rc_invoke(rva, ia, xa, &xr); break;
        case DD: {
            xa[0].g[0] = da; xa[1].g[0] = db;
            double w = ((double (*)(double, double))nf)(da, db);
            rc_invoke(rva, ia, xa, &xr); memcpy(&want, &w, 8); got = xr.q[0];
            if (w != w && xr.g[0] != xr.g[0]) got = want;   // any NaN matches any NaN
            break; }
        case FF: {
            float fa = (float)da, fb = (float)db;
            xa[0].f[0] = fa; xa[1].f[0] = fb;
            float w = ((float (*)(float, float))nf)(fa, fb);
            rc_invoke(rva, ia, xa, &xr); u32 wb; memcpy(&wb, &w, 4); want = wb; got = xr.d[0];
            if (w != w && xr.f[0] != xr.f[0]) got = want;
            break; }
        case DL: xa[0].g[0] = da; want = (u64)((i64 (*)(double))nf)(da); got = rc_invoke(rva, ia, xa, &xr); break;
        case LD: {
            xa[1].g[0] = db;
            double w = ((double (*)(i64, double))nf)(a, db);
            rc_invoke(rva, ia, xa, &xr); memcpy(&want, &w, 8); got = xr.q[0];
            if (w != w && xr.g[0] != xr.g[0]) got = want;
            break; }
        }
        snprintf(buf, sizeof buf, "%lld, %lld | %g, %g", (long long)a, (long long)b, da, db);
        check(name, buf, want, got);
    }
}

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s cases.dll\n", argv[0]); return 2; }
    rc_load_image(argv[1]);
    int n = (int)(sizeof cases / sizeof cases[0]);
    for (int k = 0; k < n; k++) {
        int before = fails;
        run_case(k);
        printf("  %-16s %s\n", cases[k].name, fails == before ? "ok" : "FAILED");
    }
    printf("%d cases, %d comparisons, %d mismatches\n", n, runs, fails);
    return fails ? 1 : 0;
}
