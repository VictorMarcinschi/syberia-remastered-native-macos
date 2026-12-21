// Translator test cases. Compiled twice: once as a Windows x64 DLL (the
// translator's input) and once natively for arm64 (the expected results).
// Our own code; no game material. No CRT: the DLL is built with /nodefaultlib.
#include <stdint.h>

#ifdef _WIN32
int _fltused = 0;  // MSVC ABI marker normally supplied by the CRT
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#endif
#define NOINLINE __attribute__((noinline))

typedef int64_t i64;
typedef uint64_t u64;
typedef int32_t i32;
typedef uint32_t u32;
typedef uint16_t u16;

// ---- integer ALU, flags, branches -----------------------------------------
EXPORT i64 t_arith(i64 a, i64 b) { return (a + b) * 3 - (a ^ b) + (a & 0xff) - (b | 7); }
EXPORT i64 t_cmp_signed(i64 a, i64 b) { return a < b ? -1 : (a > b ? 1 : 0); }
EXPORT i64 t_cmp_unsigned(u64 a, u64 b) { return a < b ? 10 : (a > b ? 20 : 30); }
EXPORT i32 t_narrow(i32 a, i32 b) { return (i32)((u32)a * 7u + (u32)b) >> 3; }
EXPORT i64 t_shifts(i64 a, i64 n) { n &= 63; return (a << n) ^ (a >> (n / 2)) ^ (i64)((u64)a >> (63 - n)); }
EXPORT u64 t_rot(u64 a, i64 n) { n &= 63; return (a << n) | (a >> ((64 - n) & 63)); }
EXPORT i64 t_divmod(i64 a, i64 b) { if (b == 0) return 0; if (b == -1) return -a; return a / b * 1000 + a % b; }
EXPORT u64 t_udivmod(u64 a, u64 b) { if (b == 0) return 0; return a / b + a % b * 3; }
EXPORT i64 t_mulhi(u64 a, u64 b) { return (i64)(((unsigned __int128)a * b) >> 64); }
EXPORT i64 t_minmax(i64 a, i64 b) { i64 lo = a < b ? a : b, hi = a < b ? b : a; return hi * 2 - lo; }
EXPORT i64 t_bits(u64 a) { return __builtin_popcountll(a) + (a ? __builtin_ctzll(a) * 100 + __builtin_clzll(a) * 10000 : 0); }
EXPORT i64 t_bool(i64 a, i64 b) { return (a == b) + 2 * (a != 0) + 4 * (b < 0) + 8 * ((u64)a >= (u64)b); }
EXPORT i64 t_sext(i64 a) { return (i64)(int8_t)a + (i64)(int16_t)a + (i64)(i32)a + (i64)(uint8_t)a + (i64)(uint16_t)a; }

// ---- loops, switch (jump tables) ------------------------------------------
EXPORT i64 t_loop(i64 n) { i64 s = 0; n &= 0xfff; for (i64 i = 0; i < n; i++) s += i * i ^ (s >> 3); return s; }
EXPORT i64 t_collatz(i64 n) { i64 k = 0; if (n < 1) return -1; while (n != 1 && k < 1000) { n = (n & 1) ? 3 * n + 1 : n / 2; k++; } return k; }
EXPORT i64 t_switch(i64 x) {
    switch (x) {
    case 0: return 11; case 1: return 23; case 2: return 37; case 3: return 41;
    case 4: return 59; case 5: return 61; case 6: return 79; case 7: return 83;
    case 8: return 97; case 9: return 101; case 10: return 113; case 12: return 127;
    default: return -x;
    }
}

// ---- calls: >4 args, recursion, function pointers, struct returns ---------
NOINLINE i64 helper6(i64 a, i64 b, i64 c, i64 d, i64 e, i64 f) { return a - b + c * d - e * 2 + f * 3; }
EXPORT i64 t_args(i64 a, i64 b) { return helper6(a, b, a + 1, b + 2, a * b, 42); }
NOINLINE i64 fib(i64 n) { return n < 2 ? n : fib(n - 1) + fib(n - 2); }
EXPORT i64 t_fib(i64 n) { return n > 25 ? -1 : fib(n); }
NOINLINE i64 op_add(i64 a, i64 b) { return a + b; }
NOINLINE i64 op_sub(i64 a, i64 b) { return a - b; }
NOINLINE i64 op_mul(i64 a, i64 b) { return a * b; }
typedef i64 (*binop)(i64, i64);
static binop const ops[3] = { op_add, op_sub, op_mul };
EXPORT i64 t_fnptr(i64 a, i64 b) { binop f = ops[(u64)(a ^ b) % 3]; return f(a, b); }
typedef struct { i64 x, y, z; } V3;
NOINLINE V3 mkv(i64 a, i64 b) { V3 v = { a + b, a - b, a * b }; return v; }
EXPORT i64 t_struct(i64 a, i64 b) { V3 v = mkv(a, b); return v.x * 3 + v.y * 5 + v.z; }

// ---- memory ------------------------------------------------------------------
EXPORT i64 t_array(i64 seed) {
    volatile i64 buf[32];
    for (int i = 0; i < 32; i++) buf[i] = seed * i + (i ^ 5);
    i64 s = 0;
    for (int i = 31; i >= 0; i -= 3) s = s * 31 + buf[i];
    return s;
}
static i64 g_counter;
EXPORT i64 t_global(i64 a) { g_counter += a; return g_counter * 2; }
static const char k_text[] = "the quick brown fox";
EXPORT i64 t_string(i64 i) { u64 h = 1469598103934665603ull; for (const char *p = k_text; *p; p++) h = (h ^ (uint8_t)*p) * 1099511628211ull; return (i64)(h ^ (u64)i); }

// ---- SSE: float and double -------------------------------------------------
EXPORT double t_fp(double a, double b) { return a * b + a / (b == 0 ? 1 : b) - (a > b ? a : b); }
EXPORT float t_fpf(float a, float b) { float r = a * 0.5f + b * 2.0f; return r < 0 ? -r : r; }
EXPORT i64 t_fpconv(double a) { if (!(a > -1e15 && a < 1e15)) return 0; return (i64)a + (i64)(float)a * 2; }
EXPORT double t_fpmix(i64 n, double x) { double s = 0; for (i64 i = 0; i < (n & 15); i++) s = s * x + (double)i; return s; }
typedef struct { float x, y, z, w; } F4;
EXPORT float t_vec(float a, float b) {
    F4 p = { a, b, a + b, a - b }, q = { b, a, 1.0f, -1.0f };
    return p.x * q.x + p.y * q.y + p.z * q.z + p.w * q.w;
}

// ---- SSE2/SSE4.1 lane operations and cmpxchg16b ----------------------------
// The Windows build uses the instructions through intrinsics; the native build
// computes the same with plain C (the reference). Both start from a and b.
#if defined(_WIN32)
#define __MM_MALLOC_H   /* no C library in the Windows build */
#include <emmintrin.h>
#include <smmintrin.h>
#define SSE41 __attribute__((target("sse4.1,cx16")))
#else
#define SSE41
static double ref_nearbyint(double v) {   // round half to even, as MXCSR's default
    double f = (double)(i64)v, r = v - f;
    if (v < 0 && r != 0) { f -= 1; r = v - f; }
    if (r > 0.5 || (r == 0.5 && ((i64)f & 1))) f += 1;
    return f;
}
static i32 ref_cvt(double v) { return (v != v || v >= 2147483648.0 || v < -2147483648.0) ? INT32_MIN : (i32)ref_nearbyint(v); }
#endif
EXPORT SSE41 NOINLINE i64 t_sse_lanes(i64 a, i64 b) {
    double d0 = (double)(a % 100000) / 8.0, d1 = (double)(b % 77777) / 4.0 + 0.5;
    float f0 = (float)(a % 999) * 0.75f, f1 = -(float)(b % 555) / 2.0f;
    u64 h = 0;
    u16 w[8]; for (int i = 0; i < 8; i++) w[i] = (u16)((u64)a >> (i * 8) ^ (u64)b >> (i * 5));
#if defined(_WIN32)
    __m128i pd = _mm_cvtpd_epi32(_mm_set_pd(d1, d0));
    __m128i ps = _mm_cvtps_epi32(_mm_set_ps(f1, f0, d1 > 0 ? 2.5f : -2.5f, 3.5f));
    __m128d lt = _mm_cmplt_pd(_mm_set_pd(d1, d0), _mm_set_pd(d0, d1));
    __m128i wv = _mm_loadu_si128((const __m128i *)w);
    __m128i lo = _mm_shufflelo_epi16(wv, 0x1b), hi = _mm_shufflehi_epi16(wv, 0x8d);
    __m128i mh = _mm_mulhi_epu16(wv, _mm_set1_epi16((short)(b | 1)));
    __m128i eq = _mm_cmpeq_epi64(wv, _mm_set_epi64x((i64)((u64)w[4] | (u64)w[5] << 16 | (u64)w[6] << 32 | (u64)w[7] << 48), a));
    u32 x = (u32)_mm_extract_epi16(wv, 5);
    i32 pdv[4], psv[4]; u64 ltv[2], lov[2], hiv[2], mhv[2], eqv[2];
    _mm_storeu_si128((__m128i *)pdv, pd); _mm_storeu_si128((__m128i *)psv, ps);
    _mm_storeu_pd((double *)ltv, lt); _mm_storeu_si128((__m128i *)lov, lo); _mm_storeu_si128((__m128i *)hiv, hi);
    _mm_storeu_si128((__m128i *)mhv, mh); _mm_storeu_si128((__m128i *)eqv, eq);
#else
    i32 pdv[4] = { ref_cvt(d0), ref_cvt(d1), 0, 0 };
    i32 psv[4] = { ref_cvt(3.5f), ref_cvt(d1 > 0 ? 2.5f : -2.5f), ref_cvt(f0), ref_cvt(f1) };
    u64 ltv[2] = { d0 < d1 ? ~0ull : 0, d1 < d0 ? ~0ull : 0 };
    u16 l16[8], h16[8], m16[8];
    for (int i = 0; i < 8; i++) { l16[i] = h16[i] = w[i]; m16[i] = (u16)(((u32)w[i] * (u16)(b | 1)) >> 16); }
    for (int i = 0; i < 4; i++) { l16[i] = w[(0x1b >> (2 * i)) & 3]; h16[4 + i] = w[4 + ((0x8d >> (2 * i)) & 3)]; }
    u64 lov[2], hiv[2], mhv[2], q[2];
    __builtin_memcpy(lov, l16, 16); __builtin_memcpy(hiv, h16, 16); __builtin_memcpy(mhv, m16, 16); __builtin_memcpy(q, w, 16);
    u64 eqv[2] = { q[0] == (u64)a ? ~0ull : 0, ~0ull };
    u32 x = w[5];
#endif
    for (int i = 0; i < 4; i++) h = h * 1000003 ^ (u32)pdv[i] ^ (u64)(u32)psv[i] << 21;
    for (int i = 0; i < 2; i++) h = h * 31 ^ ltv[i] ^ lov[i] * 3 ^ hiv[i] * 5 ^ mhv[i] * 7 ^ eqv[i] * 11;
    // cmpxchg16b: one failing and one succeeding exchange
    static __attribute__((aligned(16))) unsigned __int128 cell;
    cell = (unsigned __int128)(u64)a << 64 | (u64)b;
    unsigned __int128 o1 = __sync_val_compare_and_swap(&cell, (unsigned __int128)1, (unsigned __int128)2);
    unsigned __int128 o2 = __sync_val_compare_and_swap(&cell, o1, ~o1);
    return (i64)(h ^ x ^ (u64)o2 ^ (u64)(o2 >> 64) * 3 ^ (u64)cell * 5);
}

// Flags live across a jump into another function: MSVC's cold fragments can
// start with a conditional branch on flags their parent set (the parser in
// the game's String.Format). The fragment is a function of its own (exported
// here, a .pdata chunk in the game), so the translation passes the flags
// through Ctx.fl.
#ifdef _WIN32
__asm__(".text\n"
        ".globl t_flags_jump\n"
        "t_flags_jump:\n"
        "  cmpq %rdx, %rcx\n"
        "  jmp t_flags_frag\n"
        "  int3\n"
        ".p2align 4\n"
        ".globl t_flags_frag\n"
        "t_flags_frag:\n"
        "  je 1f\n"
        "  jb 2f\n"
        "  movl $1, %eax\n"
        "  ret\n"
        "1:\n"
        "  movl $2, %eax\n"
        "  ret\n"
        "2:\n"
        "  movl $3, %eax\n"
        "  ret\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_flags_jump -export:t_flags_frag\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_flags_jump(i64 a, i64 b) { return a == b ? 2 : ((u64)a < (u64)b ? 3 : 1); }
#endif

// A function that falls through into another one with a jump table (MSVC
// splits functions where a chained .pdata chunk starts; GameManager's
// coroutine MoveNext). Both have .pdata, so the first one's range ends where
// the second begins; the switch must still reach its cases.
#ifdef _WIN32
__asm__(".text\n"
        ".globl t_fall_switch\n"
        ".def t_fall_switch; .scl 2; .type 32; .endef\n"
        ".seh_proc t_fall_switch\n"
        "t_fall_switch:\n"
        "  subq $40, %rsp\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  movq %rcx, %rax\n"
        "  andl $7, %eax\n"
        "  .seh_endproc\n"
        ".globl t_fall_body\n"
        ".def t_fall_body; .scl 2; .type 32; .endef\n"
        ".seh_proc t_fall_body\n"
        "t_fall_body:\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  cmpl $3, %eax\n"
        "  ja 9f\n"
        "  leaq 8f(%rip), %rdx\n"
        "  movslq (%rdx,%rax,4), %rcx\n"
        "  addq %rdx, %rcx\n"
        "  jmpq *%rcx\n"
        "1: movl $10, %eax\n jmp 7f\n"
        "2: movl $20, %eax\n jmp 7f\n"
        "3: movl $30, %eax\n jmp 7f\n"
        "4: movl $40, %eax\n jmp 7f\n"
        "9: movl $99, %eax\n"
        "7: addq $40, %rsp\n"
        "  ret\n"
        "  .seh_endproc\n"
        ".section .rdata,\"dr\"\n"
        ".p2align 2\n"
        "8: .long 1b-8b, 2b-8b, 3b-8b, 4b-8b\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_fall_switch -export:t_fall_body\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_fall_switch(i64 a) {
    switch (a & 7) { case 0: return 10; case 1: return 20; case 2: return 30; case 3: return 40; default: return 99; }
}
#endif

// An entry whose code continues at a lower address (RuntimeTypeHandle.CanCastTo
// swaps its arguments, then jumps back to the icall it forwards to). The
// translation emits code in address order, so it must start at the entry.
#ifdef _WIN32
__asm__(".text\n"
        ".p2align 4\n"
        "t_back_tail:\n"
        "  leaq (%rcx,%rdx,2), %rax\n"
        "  ret\n"
        ".p2align 4\n"
        ".globl t_back_entry\n"
        "t_back_entry:\n"
        "  movq %rdx, %rax\n"
        "  movq %rcx, %rdx\n"
        "  movq %rax, %rcx\n"
        "  jmp t_back_tail\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_back_entry\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_back_entry(i64 a, i64 b) { return b + 2 * a; }
#endif

// A bounded switch with a case in another .pdata function (MSVC moves cold
// cases and the default branch into chained chunks): the case leaves by a
// tail call. The target is not the chunk's start.
#ifdef _WIN32
__asm__(".text\n"
        ".globl t_split_switch\n"
        ".def t_split_switch; .scl 2; .type 32; .endef\n"
        ".seh_proc t_split_switch\n"
        "t_split_switch:\n"
        "  subq $40, %rsp\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  movl %ecx, %eax\n"
        "  andl $3, %eax\n"
        "  cmpl $2, %eax\n"
        "  ja 9f\n"
        "  leaq 8f(%rip), %rdx\n"
        "  movslq (%rdx,%rax,4), %rcx\n"
        "  addq %rdx, %rcx\n"
        "  jmpq *%rcx\n"
        "1: movl $10, %eax\n jmp 7f\n"
        "2: movl $20, %eax\n jmp 7f\n"
        "9: movl $99, %eax\n"
        "7: addq $40, %rsp\n"
        "  ret\n"
        "  .seh_endproc\n"
        ".def t_split_cold; .scl 3; .type 32; .endef\n"
        ".seh_proc t_split_cold\n"
        "t_split_cold:\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  int3\n"
        "3: movl $30, %eax\n"
        "  addq $40, %rsp\n"
        "  ret\n"
        "  .seh_endproc\n"
        ".section .rdata,\"dr\"\n"
        ".p2align 2\n"
        "8: .long 1b-8b, 2b-8b, 3b-8b\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_split_switch\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_split_switch(i64 a) {
    switch (a & 3) { case 0: return 10; case 1: return 20; case 2: return 30; default: return 99; }
}
#endif

// MSVC's two-level switch: a byte table picks the case, a dword table of image
// RVAs maps it to an address (the game's Unity.Mathematics/serializer code).
#ifdef _WIN32
__asm__(".text\n"
        ".p2align 4\n"
        ".globl t_two_level\n"
        "t_two_level:\n"
        "  movl %ecx, %eax\n"
        "  andl $15, %eax\n"
        "  leaq __ImageBase(%rip), %r8\n"
        "  cmpl $9, %eax\n"
        "  ja .Ltl9\n"
        "  cltq\n"
        "  movzbl .Ltl_bytes@IMGREL(%r8,%rax), %eax\n"
        "  movl .Ltl_words@IMGREL(%r8,%rax,4), %ecx\n"
        "  addq %r8, %rcx\n"
        "  jmpq *%rcx\n"
        ".Ltl1: movl $100, %eax\n ret\n"
        ".Ltl2: movl $200, %eax\n ret\n"
        ".Ltl3: movl $300, %eax\n ret\n"
        ".Ltl9: movl $999, %eax\n ret\n"
        ".section .rdata,\"dr\"\n"
        ".p2align 2\n"
        ".Ltl_words: .rva .Ltl1, .Ltl2, .Ltl3\n"
        ".Ltl_bytes: .byte 0, 1, 2, 0, 1, 2, 2, 1, 0, 1\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_two_level\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_two_level(i64 a) {
    static const unsigned char pick[10] = {0, 1, 2, 0, 1, 2, 2, 1, 0, 1};
    unsigned i = (unsigned)a & 15;
    return i > 9 ? 999 : (pick[i] == 0 ? 100 : pick[i] == 1 ? 200 : 300);
}
#endif

// The image base loaded once at the entry (r12, restored by the epilogue's
// pop) and the bound checked on a copy of the index (cmp edx,N; movsxd rax,edx).
#ifdef _WIN32
__asm__(".text\n"
        ".p2align 4\n"
        ".globl t_base_reg\n"
        "t_base_reg:\n"
        "  pushq %r12\n"
        "  testq %rdx, %rdx\n"
        "  jne .Lbr_b\n"
        "  leaq __ImageBase(%rip), %r12\n"
        "  jmp .Lbr_go\n"
        ".Lbr_b: leaq __ImageBase(%rip), %r12\n"
        ".Lbr_go:\n"
        "  movl %ecx, %edx\n"
        "  andl $7, %edx\n"
        "  movl $77, %eax\n"
        "  testq %rcx, %rcx\n"
        "  js .Lbr_done\n"
        "  cmpl $4, %edx\n"
        "  ja .Lbr9\n"
        "  movslq %edx, %rax\n"
        "  movl .Lbr_words@IMGREL(%r12,%rax,4), %ecx\n"
        "  addq %r12, %rcx\n"
        "  jmpq *%rcx\n"
        ".Lbr0: movl $5, %eax\n jmp .Lbr_done\n"
        ".Lbr1: movl $6, %eax\n jmp .Lbr_done\n"
        ".Lbr2: movl $7, %eax\n jmp .Lbr_done\n"
        ".Lbr9: movl $9, %eax\n"
        ".Lbr_done: popq %r12\n"
        "  ret\n"
        ".section .rdata,\"dr\"\n"
        ".p2align 2\n"
        ".Lbr_words: .rva .Lbr0, .Lbr1, .Lbr2, .Lbr1, .Lbr0\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_base_reg\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_base_reg(i64 a) {
    static const int v[5] = {5, 6, 7, 6, 5};
    unsigned i = (unsigned)a & 7;
    return a < 0 ? 77 : (i > 4 ? 9 : v[i]);
}
#endif

// A switch split across .pdata chunks: the bound check and the base lea in
// one, the table jump in the chunk it falls into, a case in a third.
#ifdef _WIN32
__asm__(".text\n"
        ".globl t_chunk_switch\n"
        ".def t_chunk_switch; .scl 2; .type 32; .endef\n"
        ".seh_proc t_chunk_switch\n"
        "t_chunk_switch:\n"
        "  subq $40, %rsp\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  movl %ecx, %eax\n"
        "  andl $3, %eax\n"
        "  cmpl $2, %eax\n"
        "  ja .Lcs9\n"
        "  leaq __ImageBase(%rip), %rdx\n"
        "  cltq\n"
        "  .seh_endproc\n"
        ".def t_chunk_jmp; .scl 3; .type 32; .endef\n"
        ".seh_proc t_chunk_jmp\n"
        "t_chunk_jmp:\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  movl .Lcs_words@IMGREL(%rdx,%rax,4), %ecx\n"
        "  addq %rdx, %rcx\n"
        "  jmpq *%rcx\n"
        ".Lcs0: movl $41, %eax\n jmp .Lcs_done\n"
        ".Lcs9: movl $49, %eax\n"
        ".Lcs_done: addq $40, %rsp\n"
        "  ret\n"
        "  .seh_endproc\n"
        ".def t_chunk_case; .scl 3; .type 32; .endef\n"
        ".seh_proc t_chunk_case\n"
        "t_chunk_case:\n"
        "  .seh_stackalloc 40\n"
        "  .seh_endprologue\n"
        "  int3\n"
        ".Lcs1: movl $42, %eax\n"
        "  addq $40, %rsp\n"
        "  ret\n"
        "  .seh_endproc\n"
        ".section .rdata,\"dr\"\n"
        ".p2align 2\n"
        ".Lcs_words: .rva .Lcs0, .Lcs1, .Lcs0\n"
        ".section .drectve,\"yn\"\n"
        ".ascii \" -export:t_chunk_switch\"\n"
        ".text\n");
#else
EXPORT NOINLINE i64 t_chunk_switch(i64 a) {
    switch (a & 3) { case 0: case 2: return 41; case 1: return 42; default: return 49; }
}
#endif
