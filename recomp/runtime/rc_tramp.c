// Host-callable trampolines for guest functions (ABI bridge, host -> guest).
//
// Native code (the arm64 libil2cpp, Unity) calls function pointers it got
// from game code: invokers, module initializers, marshaling functions. Those
// point at x86-64 code in the mapped image. rc_tramp_for() hands out one of a
// fixed pool of precompiled host functions instead, bound to that guest
// function. A trampoline takes six integer arguments (x0-x5) and passes them
// with the Windows x64 convention (rcx rdx r8 r9, then the stack), so it fits
// every pointer/integer-only signature with up to six parameters; extra
// arguments are harmless on both sides. Float parameters are not supported.
//
// When translated code calls a trampoline address (a pointer that went
// through native code and back), rc_tramp_target() maps it back to the guest
// function, so the call stays in the guest.
#include "rc_runtime.h"
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>

#define RC_TRAMP_N 0x8000

static u64 g_target[RC_TRAMP_N];

#define T1(h) static u64 T_##h(u64 a, u64 b, u64 c, u64 d, u64 e, u64 f) { \
    const u64 args[6] = { a, b, c, d, e, f }; return rc_call_guest(g_target[0x##h], 6, args); }
#define T16(p) T1(p##0) T1(p##1) T1(p##2) T1(p##3) T1(p##4) T1(p##5) T1(p##6) T1(p##7) \
               T1(p##8) T1(p##9) T1(p##a) T1(p##b) T1(p##c) T1(p##d) T1(p##e) T1(p##f)
#define T256(p) T16(p##0) T16(p##1) T16(p##2) T16(p##3) T16(p##4) T16(p##5) T16(p##6) T16(p##7) \
                T16(p##8) T16(p##9) T16(p##a) T16(p##b) T16(p##c) T16(p##d) T16(p##e) T16(p##f)
#define T4K(p) T256(p##0) T256(p##1) T256(p##2) T256(p##3) T256(p##4) T256(p##5) T256(p##6) T256(p##7) \
               T256(p##8) T256(p##9) T256(p##a) T256(p##b) T256(p##c) T256(p##d) T256(p##e) T256(p##f)
T4K(0) T4K(1) T4K(2) T4K(3) T4K(4) T4K(5) T4K(6) T4K(7)

typedef u64 (*TFn)(u64, u64, u64, u64, u64, u64);
#define E1(h) T_##h,
#define E16(p) E1(p##0) E1(p##1) E1(p##2) E1(p##3) E1(p##4) E1(p##5) E1(p##6) E1(p##7) \
               E1(p##8) E1(p##9) E1(p##a) E1(p##b) E1(p##c) E1(p##d) E1(p##e) E1(p##f)
#define E256(p) E16(p##0) E16(p##1) E16(p##2) E16(p##3) E16(p##4) E16(p##5) E16(p##6) E16(p##7) \
                E16(p##8) E16(p##9) E16(p##a) E16(p##b) E16(p##c) E16(p##d) E16(p##e) E16(p##f)
#define E4K(p) E256(p##0) E256(p##1) E256(p##2) E256(p##3) E256(p##4) E256(p##5) E256(p##6) E256(p##7) \
               E256(p##8) E256(p##9) E256(p##a) E256(p##b) E256(p##c) E256(p##d) E256(p##e) E256(p##f)
static const TFn g_tramp[RC_TRAMP_N] = { E4K(0) E4K(1) E4K(2) E4K(3) E4K(4) E4K(5) E4K(6) E4K(7) };

static pthread_mutex_t g_lock = PTHREAD_MUTEX_INITIALIZER;
static u32 g_used;
// open-addressing maps: guest address -> index, trampoline address -> index
#define HN (RC_TRAMP_N * 2)
static u64 g_by_guest_key[HN]; static u32 g_by_guest_val[HN];
static u64 g_by_host_key[HN];  static u32 g_by_host_val[HN];

static u32 slot_of(u64 k) { return (u32)((k * 0x9e3779b97f4a7c15ull) >> 47) & (HN - 1); }

static int find(const u64 *keys, const u32 *vals, u64 k, u32 *out) {
    for (u32 s = slot_of(k);; s = (s + 1) & (HN - 1)) {
        if (keys[s] == k) { *out = vals[s]; return 1; }
        if (!keys[s]) return 0;
    }
}
static void put(u64 *keys, u32 *vals, u64 k, u32 v) {
    u32 s = slot_of(k);
    while (keys[s]) s = (s + 1) & (HN - 1);
    keys[s] = k; vals[s] = v;
}

int rc_is_guest_code(u64 addr) { return addr - (u64)(uintptr_t)g_img < g_img_size; }

u64 rc_tramp_for(u64 guest) {
    if (!guest || !rc_is_guest_code(guest)) return guest;   // null or already host code
    pthread_mutex_lock(&g_lock);
    u32 k;
    if (!find(g_by_guest_key, g_by_guest_val, guest, &k)) {
        if (g_used >= RC_TRAMP_N) {
            fprintf(stderr, "recomp: out of host->guest trampolines (%d)\n", RC_TRAMP_N);
            abort();
        }
        k = g_used++;
        g_target[k] = guest;
        put(g_by_guest_key, g_by_guest_val, guest, k);
        put(g_by_host_key, g_by_host_val, (u64)(uintptr_t)g_tramp[k], k);
    }
    pthread_mutex_unlock(&g_lock);
    return (u64)(uintptr_t)g_tramp[k];
}

u64 rc_tramp_target(u64 host) {
    u32 k;
    pthread_mutex_lock(&g_lock);
    int ok = find(g_by_host_key, g_by_host_val, host, &k);
    pthread_mutex_unlock(&g_lock);
    return ok ? g_target[k] : 0;
}

u32 rc_tramp_used(void) { return g_used; }
