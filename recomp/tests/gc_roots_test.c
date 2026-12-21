// Guest stacks and registers as GC roots (runtime/rc_runtime.c): stand-in
// Boehm functions record what the runtime's push_other_roots hook pushes.
#include "recomp.h"
#include <pthread.h>
#include <stdio.h>
#include <string.h>

// the translator's table (empty: no translated code here)
const u64 rc_pref_base = 0x180000000ull;
const u32 rc_fn_count = 0;
const u32 rc_fn_rva[1] = {0};
const GFn rc_fn_ptr[1] = {0};

typedef void (*push_proc)(void);
static push_proc g_hook;
static int g_prev_called;
static struct { void *lo, *hi; int stack; } g_pushed[64];
static int g_npushed;
void GC_set_push_other_roots(push_proc p) { g_hook = p; }
static void prev_hook(void) { g_prev_called++; }
push_proc GC_get_push_other_roots(void) { return prev_hook; }   // as if IL2CPP had set one first
void GC_push_all_eager(void *lo, void *hi) { if (g_npushed < 64) { g_pushed[g_npushed].lo = lo; g_pushed[g_npushed].hi = hi; g_pushed[g_npushed++].stack = 0; } }
void GC_push_all_stack(void *lo, void *hi) { if (g_npushed < 64) { g_pushed[g_npushed].lo = lo; g_pushed[g_npushed].hi = hi; g_pushed[g_npushed++].stack = 1; } }

Ctx *rc_thread_ctx(void);
u32 rc_guest_threads_active(void);
static int fails;
#define CHECK(c, ...) do { if (!(c)) { fails++; printf("FAIL: " __VA_ARGS__); printf("\n"); } } while (0)

static int covered(const void *p, int stack) {
    for (int i = 0; i < g_npushed; i++)
        if (g_pushed[i].stack == stack && (const char *)p >= (const char *)g_pushed[i].lo && (const char *)p < (const char *)g_pushed[i].hi)
            return 1;
    return 0;
}

static Ctx *g_worker_ctx;
static u64 g_worker_slot;   // a guest stack address below the worker's rsp... and one above
static pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
static int phase;
static void *worker(void *arg) {
    (void)arg;
    Ctx *c = rc_thread_ctx();
    c->r[4] -= 0x100;                       // as if the guest had pushed frames
    W64(c->r[4] + 8, 0x1234);               // a slot in a live frame
    g_worker_ctx = c;
    g_worker_slot = c->r[4] + 8;
    pthread_mutex_lock(&m);
    if (phase == 0) phase = 1;              // the second worker (phase 2 already) just returns
    pthread_cond_broadcast(&cv);
    while (phase < 2) pthread_cond_wait(&cv, &m);
    pthread_mutex_unlock(&m);
    return NULL;
}

int main(void) {
    Ctx *mc = rc_thread_ctx();
    CHECK(g_hook != NULL, "hook installed");
    pthread_t th;
    pthread_create(&th, NULL, worker, NULL);
    pthread_mutex_lock(&m); while (phase < 1) pthread_cond_wait(&cv, &m); pthread_mutex_unlock(&m);
    CHECK(rc_guest_threads_active() == 2, "two guest threads: %u", rc_guest_threads_active());
    g_npushed = 0; g_prev_called = 0;
    g_hook();
    CHECK(g_prev_called == 1, "previous hook chained");
    CHECK(covered((void *)(uintptr_t)g_worker_slot, 1), "worker's live frame pushed");
    CHECK(!covered((void *)(uintptr_t)(g_worker_ctx->r[4] - 64), 1), "dead area below rsp not pushed");
    CHECK(covered(&g_worker_ctx->r[3], 0) && covered(&mc->r[1], 0), "registers pushed");
    CHECK(covered((void *)(uintptr_t)(mc->r[4] + 8), 1), "main thread's stack pushed");
    pthread_mutex_lock(&m); phase = 2; pthread_cond_broadcast(&cv); pthread_mutex_unlock(&m);
    pthread_join(th, NULL);
    CHECK(rc_guest_threads_active() == 1, "slot freed at thread exit: %u", rc_guest_threads_active());
    g_npushed = 0;
    g_hook();
    CHECK(!covered(&g_worker_ctx->r[3], 0), "ended thread no longer pushed");
    Ctx *old = g_worker_ctx;
    g_worker_ctx = NULL;
    pthread_create(&th, NULL, worker, NULL);
    pthread_join(th, NULL);
    CHECK(g_worker_ctx == old, "a new thread reuses the freed slot");
    printf("gc roots: %s\n", fails ? "FAIL" : "ok");
    return fails != 0;
}
