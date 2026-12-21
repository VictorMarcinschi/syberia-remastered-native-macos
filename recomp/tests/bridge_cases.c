// ABI bridge test: translated callers. Each calls a callee from
// bridge_callees.c with arguments derived from (a, b); through the translator
// the call goes guest -> bridge thunk -> native callee. Results must match the
// all-native build. Our own code; no game material.
#include <stdint.h>

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
int _fltused = 0;
#else
#define EXPORT __attribute__((visibility("default")))
#endif
typedef int64_t i64; typedef uint64_t u64; typedef int32_t i32; typedef uint32_t u32;
typedef uint8_t u8; typedef uint16_t u16;

i64 cb_ints(i32 a, u8 b, u16 c, i64 d);
double cb_fp(double a, float b, double c, float d);
i64 cb_mixed(i32 a, double b, u8 c, float d, i64 e, double f, u16 g, const void *h);
float cb_fret(float a, i64 b);
u8 cb_bool(const void *p, u32 n);
void cb_void(i64 *out, i64 v);
i64 cb_many(i64 a, i64 b, i64 c, i64 d, i64 e, i64 f, i64 g, i64 h, i64 i, i64 j);
double cb_fstack(float a, float b, float c, float d, double e, float f);
u16 cb_narrow_ret(u16 a, u8 b);
typedef void (*Cb5)(i64, i64, i64, i64, i64 *);
i64 cb_call5(Cb5 fn, i64 a, i64 b);
void cb_store_fn(void **slot, Cb5 fn);

static u64 dbits(double d) { union { double d; u64 u; } x = { d }; return x.u; }
static u64 fbits(float f) { union { float f; u32 u; } x = { f }; return x.u; }

EXPORT i64 t_br_ints(i64 a, i64 b) { return cb_ints((i32)a, (u8)b, (u16)(a >> 7), b ^ a); }
EXPORT i64 t_br_fp(i64 a, i64 b) { return (i64)dbits(cb_fp((double)(a % 10000) / 3.0, (float)(b % 999), (double)b, 0.25f)); }
EXPORT i64 t_br_mixed(i64 a, i64 b) {
    return cb_mixed((i32)(a * 3), (double)(b % 100000) * 0.5, (u8)(a + b), (float)(a % 77), b, -1.5, (u16)b, (const void *)(uintptr_t)(a ^ 0x1234));
}
EXPORT i64 t_br_fret(i64 a, i64 b) { return (i64)fbits(cb_fret((float)(a % 4096) * 0.125f, b)); }
EXPORT i64 t_br_bool(i64 a, i64 b) { return cb_bool((const void *)(uintptr_t)a, (u32)b) ? 7 : 3; }
EXPORT i64 t_br_void(i64 a, i64 b) { i64 r = 0; cb_void(&r, a + b); return r; }
EXPORT i64 t_br_many(i64 a, i64 b) { return cb_many(a, b, a + 1, b - 1, a * 2, b * 3, a ^ b, ~a, a - b, 42); }
EXPORT i64 t_br_fstack(i64 a, i64 b) {
    return (i64)dbits(cb_fstack((float)(a % 100), 1.5f, (float)(b % 50), -2.0f, (double)(a % 1000) / 8.0, (float)(b % 9)));
}
EXPORT i64 t_br_narrow(i64 a, i64 b) { return cb_narrow_ret((u16)a, (u8)b) + 100000; }

// called back from native code (five arguments: the fifth is on the stack)
static __attribute__((noinline)) void guest_cb5(i64 a, i64 b, i64 c, i64 d, i64 *out) { *out = a * 7 + b * 3 - c + (d << 2); }
EXPORT i64 t_br_callback(i64 a, i64 b) { return cb_call5(guest_cb5, a, b); }
// a guest function pointer that went through native code, called from the guest
EXPORT i64 t_br_roundtrip(i64 a, i64 b) {
    void *slot = 0;
    cb_store_fn(&slot, guest_cb5);
    i64 r = 0;
    ((Cb5)slot)(a, b, 5, 6, &r);
    return r;
}

// ---- internal calls: resolved by name, called through host stubs ----------
#include "icall_types.h"
void *test_resolve_icall(const char *name);
static u64 f2(float a, float b) { return fbits(a) | fbits(b) << 32; }
EXPORT i64 t_ic_v3(i64 a, i64 b) {
    V3 (*f)(void *, V3, float) = test_resolve_icall("Test::V3Scale(Test.V3,System.Single)");
    V3 r = f((void *)(intptr_t)a, (V3){ (float)(b % 1000), 1.5f, (float)(a % 77) }, (float)(b % 13) * 0.25f);
    return (i64)(f2(r.x, r.y) ^ fbits(r.z) << 7);
}
EXPORT i64 t_ic_v2(i64 a, i64 b) {
    V2 (*f)(V2, V2) = test_resolve_icall("Test::V2Add(Test.V2,Test.V2)");
    V2 r = f((V2){ (float)(a % 5000), 0.5f }, (V2){ 2.25f, (float)(b % 3000) });
    return (i64)f2(r.x, r.y);
}
EXPORT i64 t_ic_span(i64 a, i64 b) {
    i64 (*f)(Span, i32, bool) = test_resolve_icall("Test::SpanOp(Test.Span,System.Int32,System.Boolean)");
    return f((Span){ a, (i32)b }, (i32)(a >> 9), (b & 1) != 0);
}
EXPORT i64 t_ic_d3(i64 a, i64 b) {
    D3 (*f)(double, i64, float, double, float, short) =
        test_resolve_icall("Test::D3Op(System.Double,System.Int64,System.Single,System.Double,System.Single,System.Int16)");
    D3 r = f((double)a / 7.0, b, (float)(a % 1000), (double)(b % 99999) * 0.5, (float)(b % 31), (short)a);
    return (i64)(dbits(r.a) ^ dbits(r.b) * 3 ^ dbits(r.c) * 5);
}
EXPORT i64 t_ic_fmix(i64 a, i64 b) {
    float (*f)(i32, float, u16, double, float, float, B2) =
        test_resolve_icall("Test::FMix(System.Int32,System.Single,System.UInt16,System.Double,System.Single,System.Single,Test.B2)");
    return (i64)fbits(f((i32)a, (float)(b % 100), (u16)a, (double)(b % 1000) / 8.0, 0.75f, (float)(a % 50), (B2){ (u8)a, (u8)b }));
}
EXPORT i64 t_ic_out(i64 a, i64 b) {
    void (*f)(void *, i64 *, u8) = test_resolve_icall("Test/Inner::Out(System.Int64&,System.Byte)");
    i64 r = 0;
    f((void *)(intptr_t)a, &r, (u8)b);
    return r;
}
EXPORT i64 t_ic_b2(i64 a, i64 b) {
    B2 (*f)(B2, u8) = test_resolve_icall("Test::B2Op(Test.B2,System.Byte)");
    B2 r = f((B2){ (u8)a, (u8)(a >> 8) }, (u8)b);
    return r.a | r.b << 8;
}
