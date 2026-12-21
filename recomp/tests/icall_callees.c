// Native implementations of the test icalls, and the name -> function lookup
// that stands in for the runtime's resolver. Built for both sides: in the
// Windows DLL test_resolve_icall is replaced by a bridge thunk into the
// harness (rc_test_resolve_icall), so translated code gets host stubs.
#include "icall_types.h"
#if defined(_WIN32)
#define EXPORT __declspec(dllexport) __attribute__((noinline))
#else
#define EXPORT __attribute__((noinline))
#endif

static V3 ic_v3_scale(void *self, V3 v, float s) {
    float k = (float)((intptr_t)self & 0xff);
    return (V3){ v.x * s + k, v.y * s - k, v.z * s };
}
static V2 ic_v2_add(V2 a, V2 b) { return (V2){ a.x + b.x, a.y - b.y }; }
static int64_t ic_span(Span s, int32_t k, bool f) { return s.p * 3 + s.n * (int64_t)k + (f ? 1000 : -7); }
static D3 ic_d3(double a, int64_t b, float c, double d, float e, int16_t g) {
    return (D3){ a + c, (double)b - d, (double)e * g };
}
static float ic_fmix(int32_t a, float b, uint16_t c, double d, float e, float f, B2 g) {
    return (float)a * 0.5f + b - (float)c + (float)d * e - f + g.a - 2 * g.b;
}
static void ic_out(void *self, int64_t *out, uint8_t v) { *out = (int64_t)(intptr_t)self * 5 + v; }
static B2 ic_b2(B2 x, uint8_t y) { return (B2){ (uint8_t)(x.a + y), (uint8_t)(x.b ^ y) }; }

#if defined(_WIN32)
// clang -O0 calls memset for some struct initializations; the DLL has no C library
void *memset(void *d, int c, unsigned long long n) {
    volatile unsigned char *p = d;
    while (n--) *p++ = (unsigned char)c;
    return d;
}
#endif

static int same(const char *a, const char *b) {   // no C library in the Windows build
    while (*a && *a == *b) a++, b++;
    return *a == *b;
}

EXPORT void *test_resolve_icall(const char *name) {
    static const struct { const char *n; void *f; } t[] = {
        { "Test::V3Scale(Test.V3,System.Single)", (void *)ic_v3_scale },
        { "Test::V2Add(Test.V2,Test.V2)", (void *)ic_v2_add },
        { "Test::SpanOp(Test.Span,System.Int32,System.Boolean)", (void *)ic_span },
        { "Test::D3Op(System.Double,System.Int64,System.Single,System.Double,System.Single,System.Int16)", (void *)ic_d3 },
        { "Test::FMix(System.Int32,System.Single,System.UInt16,System.Double,System.Single,System.Single,Test.B2)", (void *)ic_fmix },
        { "Test/Inner::Out(System.Int64&,System.Byte)", (void *)ic_out },
        { "Test::B2Op(Test.B2,System.Byte)", (void *)ic_b2 },
    };
    for (unsigned i = 0; i < sizeof t / sizeof t[0]; i++)
        if (same(t[i].n, name)) return t[i].f;
    return 0;
}
