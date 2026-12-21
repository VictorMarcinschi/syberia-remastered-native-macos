// ABI bridge test: the "native runtime" side. In the Windows DLL these are
// ordinary exports, which the translator replaces with bridge thunks (spec in
// bridge_cases.json); in the test binary the same file is compiled natively
// and the thunks call it. Our own code; no game material.
#include <stdint.h>

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#endif
typedef int64_t i64; typedef uint64_t u64; typedef int32_t i32; typedef uint32_t u32;
typedef uint8_t u8; typedef uint16_t u16;

static u64 mix(u64 h, u64 v) { h ^= v + 0x9e3779b97f4a7c15ull + (h << 6) + (h >> 2); return h * 0xff51afd7ed558ccdull; }
static u64 bits_d(double d) { union { double d; u64 u; } x = { d }; return x.u; }
static u64 bits_f(float f) { union { float f; u32 u; } x = { f }; return x.u; }

EXPORT i64 cb_ints(i32 a, u8 b, u16 c, i64 d) { return (i64)mix(mix(mix((u64)(i64)a, b), c), (u64)d); }
EXPORT double cb_fp(double a, float b, double c, float d) { return a * 3.0 + (double)b - c / 7.0 + (double)d * 0.5; }
EXPORT i64 cb_mixed(i32 a, double b, u8 c, float d, i64 e, double f, u16 g, const void *h) {
    return (i64)mix(mix(mix(mix(mix(mix(mix((u64)(i64)a, bits_d(b)), c), bits_f(d)), (u64)e), bits_d(f)), g), (u64)(uintptr_t)h);
}
EXPORT float cb_fret(float a, i64 b) { return a * 2.0f + (float)(b % 1000); }
EXPORT u8 cb_bool(const void *p, u32 n) { return ((uintptr_t)p ^ n) % 3 == 0; }
EXPORT void cb_void(i64 *out, i64 v) { *out = v * 5 + 1; }
EXPORT i64 cb_many(i64 a, i64 b, i64 c, i64 d, i64 e, i64 f, i64 g, i64 h, i64 i, i64 j) {
    return (i64)mix(mix(mix(mix(mix(mix(mix(mix(mix((u64)a, (u64)b), (u64)c), (u64)d), (u64)e), (u64)f), (u64)g), (u64)h), (u64)i), (u64)j);
}
EXPORT double cb_fstack(float a, float b, float c, float d, double e, float f) {
    return (double)a + (double)b * 2 + (double)c * 3 + (double)d * 4 + e * 5 + (double)f * 6;
}
EXPORT u16 cb_narrow_ret(u16 a, u8 b) { return (u16)(a * 3 + b); }

// Native code calling back into guest code through function pointers (the
// thunk turns each guest pointer into a trampoline).
typedef void (*Cb5)(i64, i64, i64, i64, i64 *);
EXPORT i64 cb_call5(Cb5 fn, i64 a, i64 b) {
    i64 r = 0;
    fn(a, b, a ^ b, a - b, &r);
    i64 r2 = 0;
    fn(r, 1, 2, 3, &r2);   // twice: the trampoline is reused
    return r2;
}
EXPORT void cb_store_fn(void **slot, Cb5 fn) { *slot = (void *)fn; }
