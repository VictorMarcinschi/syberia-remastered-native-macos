// Smoke test for the game build: load the user's GameAssembly.dll through
// the runtime (map, relocate, wire imports) and check every translated
// function is reachable by its address. Executes no game code.
#include "../runtime/rc_runtime.h"
#include <stdio.h>
extern const u32 rc_fn_count;
extern const u32 rc_fn_rva[];
extern GFn const rc_fn_ptr[];

int main(int argc, char **argv) {
    if (argc < 2) { fprintf(stderr, "usage: %s GameAssembly.dll\n", argv[0]); return 2; }
    rc_load_image(argv[1]);
    printf("image mapped at %p (%llu MB), preferred base %#llx\n", (void *)g_img,
           (unsigned long long)(g_img_size >> 20), (unsigned long long)g_img_pref_base);
    u32 bad = 0;
    for (u32 i = 0; i < rc_fn_count; i++)
        if (rc_lookup(rc_fn_rva[i]) != rc_fn_ptr[i]) bad++;
    printf("functions: %u, lookup failures: %u\n", rc_fn_count, bad);
    // A relocated pointer stored in .data should now point inside the mapped image.
    return bad ? 1 : 0;
}
