// C++ exceptions for translated code.
//
// The guest code follows the MSVC model: a throw calls _CxxThrowException, the
// OS walks the stack with .pdata/.xdata, and __CxxFrameHandler3/4 runs catch
// and cleanup funclets on top of the stack before resuming the catching frame
// at a continuation address. Translated frames are C/C++ frames on the host
// stack, so instead every exception is a host C++ exception:
//
//  - _CxxThrowException becomes rc_cxx_throw. A throw of Il2CppExceptionWrapper
//    (every managed exception) is rethrown as the host type of the same name,
//    so the native libil2cpp and translated code catch each other's
//    exceptions. Any other C++ type travels as RcGuestException with a heap
//    copy of the object and its ThrowInfo.
//  - A translated function with EH tables runs its body inside one try block
//    and records the EH state before every call. Its catch(...) calls
//    rc_eh_dispatch, which applies the MSVC rules to that frame: search the
//    try blocks innermost first, unwind to the try's state, fill in the catch
//    object, run the catch funclet on the guest stack, and return the
//    continuation. With no match it runs every cleanup and rethrows.
//  - Frames without EH tables are plain C compiled with unwind tables, which
//    the host unwinder passes through.
#include "rc_eh.h"
#include "rc_runtime.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>

// Same name and layout as libil2cpp's, so the two refer to one C++ type once
// linked into the same image.
struct Il2CppExceptionWrapper {
    void *ex;
    Il2CppExceptionWrapper(void *e) : ex(e) {}
};

struct RcGuestException {
    u64 obj;          // heap copy of the thrown object (guest-addressable)
    u64 throw_info;   // guest ThrowInfo
    ~RcGuestException() {}
};

static const char WRAPPER_NAME[] = ".?AUIl2CppExceptionWrapper@@";
enum : u32 { HT_IsReference = 8, HT_IsStdDotDot = 0x40 };

static void fail(const char *what) {
    fprintf(stderr, "recomp: exception handling: %s\n", what);
    abort();
}

// ---- guest MSVC throw descriptors (x64: image-relative) ----------------------
static const char *td_name(s32 td_rva) { return (const char *)(g_img + td_rva + 16); }

struct CatchableInfo { const char *name; s32 mdisp; s32 size; u32 props; };

// ThrowInfo{attributes, pmfnUnwind, pForwardCompat, pCatchableTypeArray}
// CatchableTypeArray{n, rva[n]}
// CatchableType{properties, pType, thisDisplacement{mdisp,pdisp,vdisp}, sizeOrOffset, copyFunction}
static int catchables(u64 ti, CatchableInfo *out, int max) {
    s32 cta = (s32)R32(ti + 12);
    int n = (int)R32(IMG(cta));
    if (n > max) n = max;
    for (int i = 0; i < n; i++) {
        u64 ct = IMG((s32)R32(IMG(cta) + 4 + 4 * i));
        out[i].props = R32(ct);
        out[i].name = td_name((s32)R32(ct + 4));
        out[i].mdisp = (s32)R32(ct + 8);
        out[i].size = (s32)R32(ct + 20);
    }
    return n;
}

extern "C" void rc_cxx_throw(Ctx *c) {
    u64 obj = c->r[1], ti = c->r[2];
    if (!obj && !ti)
        throw;                                     // `throw;` inside a catch funclet
    CatchableInfo ct[32];
    int n = catchables(ti, ct, 32);
    for (int i = 0; i < n; i++)
        if (!strcmp(ct[i].name, WRAPPER_NAME))
            throw Il2CppExceptionWrapper((void *)(uintptr_t)R64(obj));
    if (n == 0) fail("throw without catchable types");
    s32 size = ct[0].size > 0 ? ct[0].size : 8;
    void *copy = malloc((size_t)size);
    memcpy(copy, (const void *)(uintptr_t)obj, (size_t)size);   // copy constructors are not run
    throw RcGuestException{(u64)(uintptr_t)copy, ti};
}

// ---- running funclets on the guest stack --------------------------------------
static const u64 RET_SENTINEL = 0x5e5e5e5e5e5e5e5eull;

static u64 call_funclet(Ctx *c, GFn f, u64 frame) {
    if (!f) fail("funclet was not translated");
    u64 saved = c->r[4];
    u64 sp = ((saved < frame ? saved : frame) - 0x200) & ~0xfull;
    sp -= 32;                         // home space
    sp -= 8; W64(sp, RET_SENTINEL);
    c->r[4] = sp;
    c->r[1] = frame;                  // MSVC passes the establisher frame in rdx
    c->r[2] = frame;
    f(c);
    u64 rax = c->r[0];
    c->r[4] = saved;
    return rax;
}

static void unwind_to(Ctx *c, const RcEHInfo *eh, int from, int to, u64 frame) {
    int s = from;
    for (int guard = 0; s > to && s >= 0 && s < (int)eh->nu; guard++) {
        if (guard > 100000) fail("unwind map loops");
        if (eh->u[s].cleanup) call_funclet(c, eh->u[s].cleanup, frame);
        s = eh->u[s].next;
    }
}

// ---- matching ------------------------------------------------------------------
enum Kind { K_WRAPPER, K_GUEST, K_FOREIGN };

struct Current {
    Kind kind;
    Il2CppExceptionWrapper *wrapper;   // K_WRAPPER: the live host exception object
    RcGuestException *guest;           // K_GUEST
};

static Current classify_current() {
    Current cur{K_FOREIGN, nullptr, nullptr};
    try {
        throw;
    } catch (Il2CppExceptionWrapper &w) {
        cur.kind = K_WRAPPER; cur.wrapper = &w;
    } catch (RcGuestException &g) {
        cur.kind = K_GUEST; cur.guest = &g;
    } catch (...) {
    }
    return cur;
}

// Does handler h take the current exception? On success, fill the catch object.
static bool take(const RcEHHandler &h, const Current &cur, u64 frame) {
    bool all = !h.type || (h.adjectives & HT_IsStdDotDot);
    u64 slot = h.catch_obj ? frame + (s64)h.catch_obj : 0;
    switch (cur.kind) {
    case K_WRAPPER:
        if (!all && strcmp(h.type, WRAPPER_NAME)) return false;
        if (slot) {
            if (h.adjectives & HT_IsReference) W64(slot, (u64)(uintptr_t)cur.wrapper);
            else W64(slot, (u64)(uintptr_t)cur.wrapper->ex);
        }
        return true;
    case K_GUEST: {
        CatchableInfo ct[32];
        int n = catchables(cur.guest->throw_info, ct, 32);
        int k = -1;
        for (int i = 0; i < n && k < 0; i++)
            if (all || !strcmp(h.type, ct[i].name)) k = i;
        if (k < 0) return false;
        if (slot && !all) {
            u64 src = cur.guest->obj + (s64)ct[k].mdisp;
            if (h.adjectives & HT_IsReference) W64(slot, src);
            else memcpy((void *)(uintptr_t)slot, (const void *)(uintptr_t)src, (size_t)(ct[k].size > 0 ? ct[k].size : 8));
        }
        return true;
    }
    case K_FOREIGN:
        return all;
    }
    return false;
}

// Search tries [first, nt) that cover `state` (and, after a catch funclet of
// try `inner` threw, that enclose it).
static u64 dispatch_from(Ctx *c, const RcEHInfo *eh, int state, u64 frame, int first, const RcEHTry *inner) {
    Current cur = classify_current();
    for (u32 i = (u32)first; i < eh->nt; i++) {
        const RcEHTry &t = eh->t[i];
        if (state < t.low || state > t.high) continue;
        if (t.low <= eh->base || t.catch_high > eh->base_catch_high) continue;
        if (inner && !(t.low <= inner->low && inner->catch_high <= t.high)) continue;
        for (u32 k = 0; k < t.nh; k++) {
            const RcEHHandler &h = t.h[k];
            if (!take(h, cur, frame)) continue;
            unwind_to(c, eh, state, t.low, frame);
            // MSVC runs the catch funclet with the exception still active and
            // destroys the exception object when the catch block is left
            try {
                u64 rax = call_funclet(c, h.funclet, frame);
                // FH4 with continuations in the tables: the funclet returns an index
                if (h.ncont && rax < h.ncont) rax = IMG(h.cont[rax]);
                return rax;
            } catch (...) {
                // a throw out of the catch block: only tries around this one apply
                return dispatch_from(c, eh, t.low, frame, (int)i + 1, &t);
            }
        }
    }
    unwind_to(c, eh, state, eh->base, frame);
    throw;
}

extern "C" u64 rc_eh_dispatch(Ctx *c, const RcEHInfo *eh, int state, u64 frame) {
    return dispatch_from(c, eh, state, frame, 0, nullptr);
}

extern "C" int rc_eh_bind_imports(void) {
    return rc_bind_import_any("_CxxThrowException", rc_cxx_throw);
}
