// rc_eh_dispatch with FH4-style handlers (no game files needed). MSVC's FH4
// tables can record a catch block's continuation addresses; the catch funclet
// then returns an index into them, not an address. clang-cl emits only FH3,
// so the translated EH cases never cover this: the tables here are built by
// hand, as x64recomp.py emits them.
#include <cstdio>
#include <cstring>
#include "rc_eh.h"

// what the translator's table.c would provide: no translated functions here
extern "C" {
extern const u64 rc_pref_base = 0x180000000ull;
extern const u32 rc_fn_count = 0;
extern const u32 rc_fn_rva[1] = {0};
extern GFn const rc_fn_ptr[1] = {nullptr};
}

static u8 image[0x4000];
static u64 funclet_ret;

extern "C" int funclet(Ctx *c) {   // a catch funclet: its result in rax
    c->r[0] = funclet_ret;
    return 0;
}

static u64 dispatch(const RcEHInfo *eh, Ctx *c, u64 frame) {
    try {
        throw 42;                  // a foreign exception: only catch(...) takes it
    } catch (...) {
        return rc_eh_dispatch(c, eh, 0, frame);
    }
}

int main() {
    g_img = image;
    g_img_size = sizeof image;
    static u8 stack[0x2000];
    Ctx c;
    memset(&c, 0, sizeof c);
    u64 frame = (u64)(uintptr_t)(stack + 0x1800);
    c.r[4] = frame - 0x40;

    static const RcEHUnwind u[] = {{-1, nullptr}};
    int bad = 0;
    struct Case { const char *what; u32 ncont; u32 c0, c1; u64 ret; u64 want; } cases[] = {
        {"FH4, one continuation, index 0", 1, 0x1230, 0, 0, IMG(0x1230)},
        {"FH4, two continuations, index 1", 2, 0x1230, 0x2340, 1, IMG(0x2340)},
        {"FH4, none recorded: funclet returns the address", 0, 0, 0, IMG(0x3450), IMG(0x3450)},
        {"FH4, recorded but funclet returns an address", 1, 0x1230, 0, IMG(0x3450), IMG(0x3450)},
    };
    for (const Case &k : cases) {
        RcEHHandler h[] = {{0x40 /* HT_IsStdDotDot */, nullptr, 0, funclet, k.ncont, {k.c0, k.c1}}};
        RcEHTry t[] = {{0, 0, 1, 1, h}};
        RcEHInfo eh = {1, u, 1, t, -1, 0x40000000};
        funclet_ret = k.ret;
        u64 got = dispatch(&eh, &c, frame);
        if (got != k.want) {
            printf("FAIL %s: resumed at image+%#llx, expected image+%#llx\n", k.what,
                   (unsigned long long)(got - IMG(0)), (unsigned long long)(k.want - IMG(0)));
            bad++;
        }
    }
    printf("FH4 continuations: %s\n", bad ? "FAILED" : "ok");
    return bad != 0;
}
