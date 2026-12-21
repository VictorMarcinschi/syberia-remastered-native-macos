// C++ exceptions for translated code (see rc_eh.cpp for the model).
#pragma once
#include "recomp.h"

#ifdef __cplusplus
extern "C" {
#endif

// Tables the translator emits for every function with MSVC C++ EH data
// (FH3 or FH4), states numbered as in the original tables.
typedef struct RcEHHandler {
    u32 adjectives;          // HT_* flags from the MSVC tables
    const char *type;        // decorated type name (".?AU...@@"), NULL = catch(...)
    s32 catch_obj;           // catch object offset from the establisher frame, 0 = none
    GFn funclet;             // translated catch funclet: returns the continuation in rax
    u32 ncont;               // FH4: continuations recorded in the tables (0-2); then the
    u32 cont[2];             //   funclet returns an index into cont[] (image RVAs)
} RcEHHandler;

typedef struct RcEHTry {
    s32 low, high, catch_high;
    u32 nh;
    const RcEHHandler *h;
} RcEHTry;

typedef struct RcEHUnwind {
    s32 next;                // state reached after this entry's cleanup
    GFn cleanup;             // translated cleanup funclet, or NULL
} RcEHUnwind;

typedef struct RcEHInfo {
    u32 nu;
    const RcEHUnwind *u;
    u32 nt;                  // innermost try first
    const RcEHTry *t;
    // -1 / large for a function; for a catch funclet that shares its parent's
    // tables: the enclosing try's high and catch_high states (only tries
    // nested in the catch block apply, unwinding stops at `base`)
    s32 base, base_catch_high;
} RcEHInfo;

// Called from the catch(...) block of a translated function. `state` is the
// EH state at the call that threw, `frame` the function's establisher frame.
// Returns the continuation address to resume at, or rethrows.
u64 rc_eh_dispatch(Ctx *c, const RcEHInfo *eh, int state, u64 frame);

// Host implementation of MSVC's _CxxThrowException(pObject, pThrowInfo).
__attribute__((noreturn)) void rc_cxx_throw(Ctx *c);

#ifdef __cplusplus
}
#endif
