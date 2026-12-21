// Bring-up probe for the game build: load the user's GameAssembly.dll, then
// start the native IL2CPP runtime on the game's own metadata. il2cpp_init
// runs the translated code registration (through the ABI bridge) and the
// first managed code (class constructors, through invoker trampolines).
//   boot_game <GameAssembly.dll> <Game_Data directory> [--icalls out.jsonl | --pinvokes out.jsonl | --methods out.tsv | --check-layout]
// With --icalls it also writes every InternalCall method's signature
// (recomp/icalls.py reads it). With --methods it writes each method's code
// address (as in the Windows image, F_<address> in translated code) and its
// full name: a symbol map for crash reports. With --pinvokes it writes every
// [DllImport] method's native signature (recomp/pinvokes.py reads it).
// --check-layout checks that the runtime lays generic instances out the way
// the Windows-compiled game code expects (MSVC: a derived class's fields start
// at its base's aligned size, never in the base's tail padding).
#include "../runtime/rc_runtime.h"
#include "icall_dump.h"
#include <stdio.h>
#include <stdlib.h>

int il2cpp_init(const char *domain_name);
void il2cpp_set_data_dir(const char *data_path);
void il2cpp_set_config_dir(const char *config_path);
void *il2cpp_domain_get(void);
const Il2CppAssembly **il2cpp_domain_get_assemblies(const void *domain, size_t *size);
Il2CppClass *il2cpp_class_from_name(const Il2CppImage *, const char *ns, const char *name);
FieldInfo *il2cpp_class_get_field_from_name(Il2CppClass *, const char *name);

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: %s GameAssembly.dll Game_Data\n", argv[0]); return 2; }
    if (rc_load_image(argv[1])) return 1;
    rc_eh_bind_imports();
    char buf[4096];
    snprintf(buf, sizeof buf, "%s/il2cpp_data", argv[2]);
    il2cpp_set_data_dir(buf);
    snprintf(buf, sizeof buf, "%s/il2cpp_data/etc", argv[2]);
    il2cpp_set_config_dir(buf);
    printf("il2cpp_init ...\n");
    fflush(stdout);
    int ok = il2cpp_init("IL2CPP Root Domain");
    size_t n = 0;
    const Il2CppAssembly **as = il2cpp_domain_get_assemblies(il2cpp_domain_get(), &n);
    printf("il2cpp_init returned %d; %zu assemblies loaded; %u host->guest trampolines; %llu calls into game code\n",
           ok, n, rc_tramp_used(), (unsigned long long)rc_guest_calls);
    if (ok && argc >= 5 && !strcmp(argv[3], "--methods")) {
        FILE *f = fopen(argv[4], "w");
        if (!f) { perror(argv[4]); return 1; }
        size_t k = 0;
        for (size_t a = 0; a < n; a++) {
            const Il2CppImage *img = il2cpp_assembly_get_image(as[a]);
            for (size_t ci = 0; ci < il2cpp_image_get_class_count(img); ci++) {
                Il2CppClass *cls = (Il2CppClass *)il2cpp_image_get_class(img, ci);
                char *cn = il2cpp_type_get_name(il2cpp_class_get_type(cls));
                void *it = NULL;
                const MethodInfo *m;
                while ((m = il2cpp_class_get_methods(cls, &it))) {
                    u64 ptr = *(const u64 *)m;   // MethodInfo.methodPointer: a guest address
                    if (!rc_is_guest_code(ptr)) continue;
                    fprintf(f, "%llx\t%s::%s\n", (unsigned long long)(ptr - (u64)(uintptr_t)g_img + g_img_pref_base),
                            cn, il2cpp_method_get_name(m));
                    k++;
                }
                il2cpp_free(cn);
            }
        }
        fclose(f);
        printf("%zu method addresses written to %s\n", k, argv[4]);
    }
    if (ok && argc >= 5 && !strcmp(argv[3], "--pinvokes")) {
        int k = pinvoke_dump(as, n, argv[4]);
        printf("%d P/Invoke methods written to %s\n", k, argv[4]);
        if (k < 0) return 1;
    }
    if (ok && argc >= 5 && !strcmp(argv[3], "--icalls")) {
        int k = icall_dump(as, n, argv[4]);
        printf("%d internal calls written to %s\n", k, argv[4]);
        if (k < 0) return 1;
    }
    if (ok && argc >= 4 && !strcmp(argv[3], "--check-layout")) {
        // VolumeParameter<T> : VolumeParameter { bool m_OverrideState; } { T m_Value; }
        // The game's Vector4Parameter.Interp writes m_Value at 0x18; with
        // clang's rule the runtime would put it in the tail padding, at 0x14.
        Il2CppClass *v4 = NULL;
        for (size_t a = 0; a < n && !v4; a++)
            v4 = il2cpp_class_from_name(il2cpp_assembly_get_image(as[a]), "UnityEngine.Rendering", "Vector4Parameter");
        if (!v4) { printf("layout: no Vector4Parameter in this game; nothing to check\n"); return 0; }
        Il2CppClass *base = il2cpp_class_get_parent(v4);
        FieldInfo *f = base ? il2cpp_class_get_field_from_name(base, "m_Value") : NULL;
        size_t off = f ? il2cpp_field_get_offset(f) : 0;
        printf("layout: %s.m_Value at %#zx (the game code expects 0x18)\n", base ? il2cpp_class_get_name(base) : "?", off);
        return off == 0x18 ? 0 : 1;
    }
    return ok ? 0 : 1;
}
