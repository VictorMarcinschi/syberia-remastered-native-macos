// Host-side API of the recompiled-code runtime.
#pragma once
#include "recomp.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef void (*rc_host_fn)(Ctx *c);   // reads args from c, writes rax/xmm0

int rc_load_image(const char *path);                 // map + relocate the user's PE
int rc_bind_import(const char *dll_bang_name, rc_host_fn impl);
int rc_bind_import_any(const char *function, rc_host_fn impl);   // every DLL's import of that name
int rc_eh_bind_imports(void);    // binds _CxxThrowException etc. (rc_eh.cpp); returns imports bound
int rc_win32_bind_imports(void); // CoTaskMem*, GlobalAlloc/Free (rc_runtime.c); returns imports bound
GFn rc_lookup(u64 rva);
Ctx *rc_thread_ctx(void);

// Call a translated function by RVA with up to 4 Windows-x64 arguments.
// Integer args go in rcx/rdx/r8/r9 and float args in xmm0-3; both are set for
// each position, which is harmless. Returns rax; *xret receives xmm0.
u64 rc_invoke(u64 rva, const u64 iargs[4], const X128 xargs[4], X128 *xret);

// Call guest code at a host address inside the image with n integer
// arguments (Windows x64: rcx rdx r8 r9, then the stack). Returns rax.
u64 rc_call_guest(u64 target, int n, const u64 *args);
extern u64 rc_guest_calls;   // how many such calls were made (diagnostics)

// Guest-callable stubs for host functions: a call from translated code to the
// returned address runs fn(c, data) (arguments in c, Windows x64), then returns.
typedef void (*rc_stub_fn)(Ctx *c, void *data);
u64 rc_host_stub(rc_stub_fn fn, void *data);
u32 rc_host_stubs_used(void);

// Host-callable trampolines for guest functions (rc_tramp.c).
u64 rc_tramp_for(u64 guest);      // host function pointer that runs `guest`
u64 rc_tramp_target(u64 host);    // the guest function behind a trampoline, or 0
u32 rc_tramp_used(void);
int rc_is_guest_code(u64 addr);

#ifdef __cplusplus
}
#endif
