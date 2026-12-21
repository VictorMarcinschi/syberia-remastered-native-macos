// Writes every InternalCall method in the loaded metadata, with the C-level
// shape of its signature, as JSON (one object per line). Used by boot_game
// --icalls; recomp/icalls.py turns it into typed guest->host thunks.
#pragma once
#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <dlfcn.h>

typedef struct Il2CppType Il2CppType;
typedef struct Il2CppClass Il2CppClass;
typedef struct MethodInfo MethodInfo;
typedef struct FieldInfo FieldInfo;
typedef struct Il2CppImage Il2CppImage;
typedef struct Il2CppAssembly Il2CppAssembly;

const Il2CppImage *il2cpp_assembly_get_image(const Il2CppAssembly *);
size_t il2cpp_image_get_class_count(const Il2CppImage *);
const Il2CppClass *il2cpp_image_get_class(const Il2CppImage *, size_t);
const MethodInfo *il2cpp_class_get_methods(Il2CppClass *, void **);
FieldInfo *il2cpp_class_get_fields(Il2CppClass *, void **);
const Il2CppType *il2cpp_class_get_type(Il2CppClass *);
Il2CppClass *il2cpp_class_from_type(const Il2CppType *);
Il2CppClass *il2cpp_class_from_il2cpp_type(const Il2CppType *);
const Il2CppType *il2cpp_class_enum_basetype(Il2CppClass *);
int il2cpp_class_is_enum(const Il2CppClass *);
int il2cpp_class_is_generic(const Il2CppClass *);
int32_t il2cpp_class_value_size(Il2CppClass *, uint32_t *align);
const char *il2cpp_method_get_name(const MethodInfo *);
uint32_t il2cpp_method_get_flags(const MethodInfo *, uint32_t *iflags);
uint32_t il2cpp_method_get_param_count(const MethodInfo *);
const Il2CppType *il2cpp_method_get_param(const MethodInfo *, uint32_t);
const Il2CppType *il2cpp_method_get_return_type(const MethodInfo *);
char *il2cpp_type_get_name(const Il2CppType *);
int il2cpp_type_get_type(const Il2CppType *);
int il2cpp_type_is_byref(const Il2CppType *);
int il2cpp_field_get_flags(FieldInfo *);
size_t il2cpp_field_get_offset(FieldInfo *);
const Il2CppType *il2cpp_field_get_type(FieldInfo *);
void il2cpp_free(void *);
uint32_t il2cpp_method_get_token(const MethodInfo *);
const Il2CppImage *il2cpp_class_get_image(Il2CppClass *);
const char *il2cpp_image_get_name(const Il2CppImage *);
void *il2cpp_resolve_icall(const char *name);

static void icd_type(FILE *f, const Il2CppType *t, int depth) {
    if (il2cpp_type_is_byref(t)) { fputs("\"ptr\"", f); return; }
    switch (il2cpp_type_get_type(t)) {
    case 0x01: fputs("\"void\"", f); return;
    case 0x02: fputs("\"bool\"", f); return;
    case 0x03: fputs("\"u16\"", f); return;
    case 0x04: fputs("\"s8\"", f); return;
    case 0x05: fputs("\"u8\"", f); return;
    case 0x06: fputs("\"s16\"", f); return;
    case 0x07: fputs("\"u16\"", f); return;
    case 0x08: fputs("\"s32\"", f); return;
    case 0x09: fputs("\"u32\"", f); return;
    case 0x0a: fputs("\"s64\"", f); return;
    case 0x0b: fputs("\"u64\"", f); return;
    case 0x0c: fputs("\"f32\"", f); return;
    case 0x0d: fputs("\"f64\"", f); return;
    case 0x18: fputs("\"s64\"", f); return;   // IntPtr
    case 0x19: fputs("\"u64\"", f); return;   // UIntPtr
    case 0x11: case 0x15: {                   // value type, generic instance
        Il2CppClass *k = il2cpp_class_from_il2cpp_type(t);
        if (il2cpp_type_get_type(t) == 0x15) {
            // generic instance: a value type only if the class has a value size
            uint32_t a = 0;
            extern int il2cpp_class_is_valuetype(const Il2CppClass *);
            if (!il2cpp_class_is_valuetype(k)) { fputs("\"ptr\"", f); return; }
            (void)a;
        }
        if (il2cpp_class_is_enum(k)) { icd_type(f, il2cpp_class_enum_basetype(k), depth); return; }
        uint32_t align = 0;
        int32_t size = il2cpp_class_value_size(k, &align);
        char *n = il2cpp_type_get_name(t);
        fprintf(f, "{\"struct\":\"%s\",\"size\":%d,\"align\":%u,\"fields\":[", n, size, align);
        il2cpp_free(n);
        void *it = NULL; FieldInfo *fi; int first = 1;
        while (depth < 16 && (fi = il2cpp_class_get_fields(k, &it))) {
            if (il2cpp_field_get_flags(fi) & 0x10) continue;   // static
            fprintf(f, "%s[%zu,", first ? "" : ",", il2cpp_field_get_offset(fi) - 16);
            icd_type(f, il2cpp_field_get_type(fi), depth + 1);
            fputc(']', f);
            first = 0;
        }
        fputs("]}", f);
        return;
    }
    default: fputs("\"ptr\"", f); return;   // objects, strings, arrays, pointers
    }
}

int il2cpp_init(const char *domain_name);
static Dl_info self_info;   // the game library (which defines il2cpp_init)

static int icall_dump(const Il2CppAssembly **as, size_t nas, const char *path) {
    FILE *f = fopen(path, "w");
    if (!f) { perror(path); return -1; }
    int n = 0;
    for (size_t a = 0; a < nas; a++) {
        const Il2CppImage *im = il2cpp_assembly_get_image(as[a]);
        size_t nc = il2cpp_image_get_class_count(im);
        for (size_t ci = 0; ci < nc; ci++) {
            Il2CppClass *k = (Il2CppClass *)il2cpp_image_get_class(im, ci);
            void *it = NULL; const MethodInfo *m;
            while ((m = il2cpp_class_get_methods(k, &it))) {
                uint32_t iflags = 0, flags = il2cpp_method_get_flags(m, &iflags);
                if (!(iflags & 0x1000)) continue;   // METHOD_IMPL_ATTRIBUTE_INTERNAL_CALL
                char name[4096];
                size_t ln = 0;
                char *cn = il2cpp_type_get_name(il2cpp_class_get_type(k));
                ln += (size_t)snprintf(name + ln, sizeof name - ln, "%s::%s(", cn, il2cpp_method_get_name(m));
                il2cpp_free(cn);
                uint32_t np = il2cpp_method_get_param_count(m);
                for (uint32_t p = 0; p < np && ln < sizeof name; p++) {
                    char *pn = il2cpp_type_get_name(il2cpp_method_get_param(m, p));
                    ln += (size_t)snprintf(name + ln, sizeof name - ln, "%s%s", p ? "," : "", pn);
                    il2cpp_free(pn);
                }
                if (ln < sizeof name) snprintf(name + ln, sizeof name - ln, ")");
                // where the native runtime implements it (offset in this library; 0: not in
                // the runtime, e.g. registered by UnityPlayer), and the method's image and
                // token, which index the game's method pointers
                void *impl = il2cpp_resolve_icall(name);
                Dl_info di;
                unsigned long long off = 0;
                if (impl && dladdr(impl, &di) && dladdr((void *)&il2cpp_init, &self_info) && di.dli_fbase == self_info.dli_fbase)
                    off = (unsigned long long)((uintptr_t)impl - (uintptr_t)di.dli_fbase);
                fprintf(f, "{\"name\":\"%s\",\"static\":%d,\"image\":\"%s\",\"token\":%u,\"native\":%llu", name,
                        (flags & 0x10) ? 1 : 0, il2cpp_image_get_name(il2cpp_class_get_image(k)), il2cpp_method_get_token(m), off);
                fputs(",\"ret\":", f);
                if (il2cpp_class_is_generic(k)) { fputs("null}\n", f); continue; }
                icd_type(f, il2cpp_method_get_return_type(m), 0);
                fputs(",\"params\":[", f);
                for (uint32_t p = 0; p < np; p++) {
                    if (p) fputc(',', f);
                    icd_type(f, il2cpp_method_get_param(m, p), 0);
                }
                fputs("]}\n", f);
                n++;
            }
        }
    }
    fclose(f);
    return n;
}

// ---- P/Invoke signatures (boot_game --pinvokes) ------------------------------
// Every method with [DllImport] (METHOD_ATTRIBUTE_PINVOKE_IMPL), as the native
// side sees it after default marshaling: bool as a 4-byte Win32 BOOL, char as
// UTF-16, strings/arrays/byrefs as pointers, a delegate as a function pointer
// ({"fnptr": its Invoke signature}). recomp/pinvokes.py reads it.
Il2CppClass *il2cpp_class_get_parent(Il2CppClass *);
const char *il2cpp_class_get_name(Il2CppClass *);
const char *il2cpp_class_get_namespace(Il2CppClass *);
const MethodInfo *il2cpp_class_get_method_from_name(Il2CppClass *, const char *, int);

static int pid_is_delegate(Il2CppClass *k) {
    for (Il2CppClass *p = k ? il2cpp_class_get_parent(k) : NULL; p; p = il2cpp_class_get_parent(p))
        if (!strcmp(il2cpp_class_get_name(p), "MulticastDelegate") && !strcmp(il2cpp_class_get_namespace(p), "System"))
            return 1;
    return 0;
}

static void pid_type(FILE *f, const Il2CppType *t, int depth) {
    if (!il2cpp_type_is_byref(t)) {
        int tt = il2cpp_type_get_type(t);
        if (tt == 0x02) { fputs("\"s32\"", f); return; }   // bool -> BOOL
        if (tt == 0x12 && depth < 2) {                     // class: a delegate becomes a function pointer
            Il2CppClass *k = il2cpp_class_from_il2cpp_type(t);
            if (pid_is_delegate(k)) {
                const MethodInfo *inv = il2cpp_class_get_method_from_name(k, "Invoke", -1);
                fputs("{\"fnptr\":[", f);
                uint32_t np = inv ? il2cpp_method_get_param_count(inv) : 0;
                for (uint32_t p = 0; p < np; p++) {
                    if (p) fputc(',', f);
                    pid_type(f, il2cpp_method_get_param(inv, p), depth + 1);
                }
                fputs("],\"ret\":", f);
                if (inv) pid_type(f, il2cpp_method_get_return_type(inv), depth + 1); else fputs("\"void\"", f);
                fputc('}', f);
                return;
            }
        }
    }
    icd_type(f, t, 0);
}

static int pinvoke_dump(const Il2CppAssembly **as, size_t nas, const char *path) {
    FILE *f = fopen(path, "w");
    if (!f) { perror(path); return -1; }
    int n = 0;
    for (size_t a = 0; a < nas; a++) {
        const Il2CppImage *im = il2cpp_assembly_get_image(as[a]);
        size_t nc = il2cpp_image_get_class_count(im);
        for (size_t ci = 0; ci < nc; ci++) {
            Il2CppClass *k = (Il2CppClass *)il2cpp_image_get_class(im, ci);
            if (il2cpp_class_is_generic(k)) continue;
            void *it = NULL; const MethodInfo *m;
            while ((m = il2cpp_class_get_methods(k, &it))) {
                uint32_t iflags = 0, flags = il2cpp_method_get_flags(m, &iflags);
                if (!(flags & 0x2000)) continue;   // METHOD_ATTRIBUTE_PINVOKE_IMPL
                char *cn = il2cpp_type_get_name(il2cpp_class_get_type(k));
                fprintf(f, "{\"name\":\"%s\",\"class\":\"%s\",\"image\":\"%s\",\"ret\":", il2cpp_method_get_name(m), cn,
                        il2cpp_image_get_name(im));
                il2cpp_free(cn);
                pid_type(f, il2cpp_method_get_return_type(m), 0);
                fputs(",\"params\":[", f);
                uint32_t np = il2cpp_method_get_param_count(m);
                for (uint32_t p = 0; p < np; p++) {
                    if (p) fputc(',', f);
                    pid_type(f, il2cpp_method_get_param(m, p), 0);
                }
                fputs("]}\n", f);
                n++;
            }
        }
    }
    fclose(f);
    return n;
}
