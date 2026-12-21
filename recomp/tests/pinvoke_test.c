// Checks the Windows system P/Invoke shims (runtime/rc_pinvoke.c) against the
// Windows behaviour the class library relies on: return values, the last
// error (errno), structure layouts, arguments on the stack. Runs in a fresh
// temporary folder. Our code; no game data.
#include "rc_runtime.h"
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

// no translated code here: an empty function table
const u64 rc_pref_base = 0;
const u32 rc_fn_count = 0;
const u32 rc_fn_rva[1];
GFn const rc_fn_ptr[1];

rc_stub_fn rc_pinvoke_shim(const char *module, const char *entry);
u64 rc_pinvoke_system(const char *module, const char *entry);

static int fails;
#define CHECK(cond, ...) do { if (!(cond)) { fails++; printf("FAIL %s:%d: ", __FILE__, __LINE__); printf(__VA_ARGS__); printf("\n"); } } while (0)

static u64 g_stack[64];
static int g_err;

// call module!entry with Windows x64 arguments; returns rax, the last error in g_err
static u64 call(const char *module, const char *entry, int n, const u64 *a) {
    rc_stub_fn fn = rc_pinvoke_shim(module, entry);
    if (!fn) { fails++; printf("FAIL: no shim for %s!%s\n", module, entry); return 0; }
    Ctx c;
    memset(&c, 0, sizeof c);
    c.r[4] = (u64)(uintptr_t)&g_stack[8];   // rsp at the callee's entry: return address slot
    static const int reg[4] = {1, 2, 8, 9};
    for (int i = 0; i < n; i++) {
        if (i < 4) c.r[reg[i]] = a[i];
        else g_stack[8 + 5 + (i - 4)] = a[i];   // above the return address and the 32-byte shadow space
    }
    errno = 12345;
    fn(&c, NULL);
    g_err = errno;
    return c.r[0];
}
#define CALL(m, e, ...) call(m, e, sizeof((u64[]){__VA_ARGS__}) / 8, (u64[]){__VA_ARGS__})
#define PTR(p) ((u64)(uintptr_t)(p))

// UTF-8 -> NUL-terminated UTF-16 (ASCII and 2-byte forms are enough here)
static u16 *W(const char *s) {
    static u16 bufs[8][1024];
    static int k;
    u16 *o = bufs[k++ & 7];
    size_t n = 0;
    for (const unsigned char *p = (const unsigned char *)s; *p;) {
        if (*p >= 0xC0) { o[n++] = (u16)((p[0] & 0x1F) << 6 | (p[1] & 0x3F)); p += 2; }
        else o[n++] = *p++;
    }
    o[n] = 0;
    return o;
}
static void narrow(const u16 *w, size_t n, char *out) {
    for (size_t i = 0; i < n; i++) out[i] = (char)w[i];
    out[n] = 0;
}

// ---- plugin bridge ---------------------------------------------------------------
typedef void (*rc_pinvoke_thunk)(Ctx *c, void *fn);
typedef struct { const char *name; rc_pinvoke_thunk thunk; } rc_pinvoke_row;
extern const unsigned rc_pinvoke_count __attribute__((weak));
extern const rc_pinvoke_row rc_pinvoke_table[] __attribute__((weak));
u64 rc_pinvoke_plugin(const char *module, const char *entry);
int rc_host_stub_lookup(u64 stub, rc_stub_fn *fn, void **data);
#include <dlfcn.h>

static rc_pinvoke_thunk thunk_of(const char *name) {
    for (unsigned i = 0; i < rc_pinvoke_count; i++)
        if (!strcmp(rc_pinvoke_table[i].name, name)) return rc_pinvoke_table[i].thunk;
    return NULL;
}

// a Windows x64 call: integer args in a[], float lanes in f[] (positions < 4 in xmm, the rest on the stack)
static Ctx pcall(const char *name, void *fn, int n, const u64 *a, const double *f, const int *isf, const int *isd) {
    Ctx c;
    memset(&c, 0, sizeof c);
    c.r[4] = (u64)(uintptr_t)&g_stack[8];
    static const int reg[4] = {1, 2, 8, 9};
    for (int i = 0; i < n; i++) {
        u64 v = a[i];
        if (isf[i]) { float x = (float)f[i]; v = 0; memcpy(&v, &x, 4); if (i < 4) c.x[i].f[0] = x; }
        else if (isd[i]) { double x = f[i]; memcpy(&v, &x, 8); if (i < 4) c.x[i].g[0] = x; }
        if (i < 4) { if (!isf[i] && !isd[i]) c.r[reg[i]] = v; }
        else g_stack[8 + 5 + (i - 4)] = v;
    }
    rc_pinvoke_thunk t = thunk_of(name);
    if (!t) { fails++; printf("FAIL: no thunk for %s\n", name); return c; }
    t(&c, fn);
    return c;
}

static int32_t host_cb(uint32_t type, int64_t ev, int64_t params) { return (int32_t)(type * 1000 + (ev == 0x1234) * 10 + (params == 0x5678)); }

static void plugin_checks(void) {
    CHECK(rc_pinvoke_plugin("tplug", "tp_scale") != 0, "plugin stub for tplug!tp_scale");
    CHECK(rc_pinvoke_plugin("tplug.dll", "tp_nothing") == 0, "missing entry point: native resolver");
    CHECK(rc_pinvoke_plugin("tplug", "tp_left_out") == 0, "left-out function: native resolver");
    CHECK(rc_pinvoke_plugin("noplug", "x") == 0, "missing plugin: native resolver");
    CHECK(rc_pinvoke_plugin("kernel32", "CreateFileW") == 0, "system libraries are not plugins");
    char path[4200];
    snprintf(path, sizeof path, "%s/libtplug.dylib", getenv("RC_PLUGIN_DIR") ? getenv("RC_PLUGIN_DIR") : ".");
    void *h = dlopen(path, RTLD_NOW);
    if (!h) { fails++; printf("FAIL: %s\n", dlerror()); return; }
    int32_t out = 0;
    u32 pair[2] = {0, 0};
    {
        u64 a[3] = {7, 0, PTR(&out)}; double f[3] = {0, 1.25, 0}; int isf[3] = {0, 1, 0}, isd[3] = {0};
        Ctx c = pcall("tp_scale", dlsym(h, "tp_scale"), 3, a, f, isf, isd);
        CHECK(c.r[0] == 0 && out == 132, "float in xmm1: %d", out);
    }
    {
        u64 a[3] = {9, 0xBBBBBBBB00000011ull, PTR(pair)}; double f[3] = {0}; int isf[3] = {0}, isd[3] = {0};
        Ctx c = pcall("tp_pid", dlsym(h, "tp_pid"), 3, a, f, isf, isd);
        CHECK((s32)c.r[0] == 9 && pair[0] == 0x11 && pair[1] == 0xBBBBBBBB, "8-byte struct by value: %x %x", pair[0], pair[1]);
    }
    {
        u64 a[8] = {1, 2, 3, 4, 0, 6, 0, 8}; double f[8] = {0, 0, 0, 0, 2.0, 0, 3.0, 0};
        int isf[8] = {0, 0, 0, 0, 1, 0, 0, 0}, isd[8] = {0, 0, 0, 0, 0, 0, 1, 0};
        Ctx c = pcall("tp_many", dlsym(h, "tp_many"), 8, a, f, isf, isd);
        CHECK((s32)c.r[0] == 1 + 4 + 9 + 16 + 10 + 36 + 21 + 64, "stack args, float and double: %d", (s32)c.r[0]);
    }
    {
        u64 a[2] = {PTR(host_cb), 3}; double f[2] = {0}; int isf[2] = {0}, isd[2] = {0};
        Ctx c = pcall("tp_callback", dlsym(h, "tp_callback"), 2, a, f, isf, isd);
        CHECK((s32)c.r[0] == 3012, "callback: %d", (s32)c.r[0]);
    }
    {   // FMOD loadPlugin: a Mac build beside the library is used, a missing one is skipped
        u64 stub = rc_pinvoke_plugin("tplug", "FMOD5_System_LoadPlugin");
        CHECK(stub != 0, "loadPlugin stub");
        rc_stub_fn fn = NULL; void *data = NULL;
        CHECK(rc_host_stub_lookup(stub, &fn, &data), "loadPlugin stub lookup");
        const char *(*last)(void) = (const char *(*)(void))dlsym(h, "tp_last_loaded");
        uint32_t handle = 5;
        Ctx c; memset(&c, 0, sizeof c); c.r[4] = (u64)(uintptr_t)&g_stack[8];
        c.r[1] = 1; c.r[2] = PTR("/Applications/Game.app/Contents/Plugins/tplug.dylib"); c.r[8] = PTR(&handle); c.r[9] = 0;
        if (fn) fn(&c, data);
        CHECK((s32)c.r[0] == 0 && handle == 77 && strstr(last(), "/libtplug.dylib"), "Mac build loaded: %d %u %s", (s32)c.r[0], handle, last());
        handle = 5;
        c.r[2] = PTR("/Applications/Game.app/Contents/Plugins/NoSuchPlugin.dylib");
        if (fn) fn(&c, data);
        CHECK((s32)c.r[0] == 0 && handle == 0, "missing plugin skipped: %d %u", (s32)c.r[0], handle);
    }
    {
        u64 a[2] = {0}; double f[2] = {1.5, 2.25}; int isf[2] = {1, 0}, isd[2] = {0, 1};
        Ctx c = pcall("tp_ret_float", dlsym(h, "tp_ret_float"), 2, a, f, isf, isd);
        CHECK(c.x[0].f[0] == 3.75f, "float return in xmm0: %g", c.x[0].f[0]);
    }
}

int main(void) {
    char tmpl[] = "/tmp/rc_pinvoke_XXXXXX";
    char *root = mkdtemp(tmpl);
    if (!root) { perror("mkdtemp"); return 1; }
    char p[1024], q[1024];

    // bcrypt: random bytes, STATUS_SUCCESS
    u8 rnd[64] = {0};
    CHECK(CALL("BCrypt.dll", "BCryptGenRandom", 0, PTR(rnd), sizeof rnd, 2) == 0, "BCryptGenRandom status");
    int nz = 0;
    for (size_t i = 0; i < sizeof rnd; i++) nz += rnd[i] != 0;
    CHECK(nz > 32, "BCryptGenRandom filled %d of 64 bytes", nz);

    // directories, with Windows separators and the extended prefix
    snprintf(p, sizeof p, "\\\\?\\%s\\saves", root);
    for (char *s = p + 4; *s; s++) if (*s == '/') *s = '\\';
    CHECK(CALL("kernel32.dll", "CreateDirectoryW", PTR(W(p)), 0) == 1, "CreateDirectoryW");
    snprintf(q, sizeof q, "%s/saves", root);
    struct stat st;
    CHECK(stat(q, &st) == 0 && S_ISDIR(st.st_mode), "directory made at %s", q);
    CHECK(CALL("kernel32.dll", "CreateDirectoryW", PTR(W(p)), 0) == 0 && g_err == 183, "CreateDirectoryW again: %d", g_err);
    snprintf(p, sizeof p, "%s/missing/x", root);
    CHECK(CALL("kernel32.dll", "CreateDirectoryW", PTR(W(p)), 0) == 0 && g_err == 3, "CreateDirectoryW no parent: %d", g_err);

    // CreateFileW: disposition and flags are stack arguments 5 and 6
    snprintf(p, sizeof p, "%s/saves/slot1.sav", root);
    u64 h = CALL("kernel32.dll", "CreateFileW", PTR(W(p)), 0x40000000, 0, 0, 1 /*CREATE_NEW*/, 0x80, 0);
    CHECK(h != ~0ull && h != 0, "CreateFileW CREATE_NEW");
    CHECK(CALL("kernel32.dll", "CloseHandle", h) == 1, "CloseHandle");
    CHECK(CALL("kernel32.dll", "CloseHandle", h) == 0 && g_err == 6, "CloseHandle twice: %d", g_err);
    CHECK(CALL("kernel32.dll", "CreateFileW", PTR(W(p)), 0x40000000, 0, 0, 1, 0x80, 0) == ~0ull && g_err == 80,
          "CreateFileW CREATE_NEW on a file: %d", g_err);
    h = CALL("kernel32.dll", "CreateFileW", PTR(W(p)), 0x80000000, 1, 0, 4 /*OPEN_ALWAYS*/, 0x80, 0);
    CHECK(h != ~0ull && g_err == 183, "CreateFileW OPEN_ALWAYS on a file: last error %d", g_err);
    CALL("kernel32.dll", "CloseHandle", h);
    snprintf(q, sizeof q, "%s/saves/slot1.sav", root);   // ten bytes, written by its POSIX path
    FILE *f = fopen(q, "w"); fputs("0123456789", f); fclose(f);
    snprintf(q, sizeof q, "%s/saves/.hidden", root);
    f = fopen(q, "w"); fclose(f);

    // GetFileAttributesExW: WIN32_FILE_ATTRIBUTE_DATA
    u8 fad[36];
    CHECK(CALL("kernel32.dll", "GetFileAttributesExW", PTR(W(p)), 0, PTR(fad)) == 1, "GetFileAttributesExW");
    CHECK(R32(fad) == 0x20, "file attributes %#x", R32(fad));
    CHECK(R32(fad + 28) == 0 && R32(fad + 32) == 10, "file size %u:%u", R32(fad + 28), R32(fad + 32));
    u64 wt = (u64)R32(fad + 24) << 32 | R32(fad + 20);
    u64 now = ((u64)time(NULL) + 11644473600ull) * 10000000ull;
    CHECK(wt <= now + 20000000ull && wt + 600ull * 10000000ull > now, "last write FILETIME %llu near now %llu",
          (unsigned long long)wt, (unsigned long long)now);
    snprintf(q, sizeof q, "%s\\saves", root);
    CHECK(CALL("kernel32.dll", "GetFileAttributesExW", PTR(W(q)), 0, PTR(fad)) == 1 && R32(fad) == 0x10, "directory attributes");
    snprintf(q, sizeof q, "%s/saves/none.sav", root);
    CHECK(CALL("kernel32.dll", "GetFileAttributesExW", PTR(W(q)), 0, PTR(fad)) == 0 && g_err == 2, "missing file: %d", g_err);
    snprintf(q, sizeof q, "%s/nodir/none.sav", root);
    CHECK(CALL("kernel32.dll", "GetFileAttributesExW", PTR(W(q)), 0, PTR(fad)) == 0 && g_err == 3, "missing directory: %d", g_err);

    // FindFirstFileExW / FindNextFileW over "dir\*"
    u8 fd[592];
    snprintf(q, sizeof q, "%s\\saves\\*", root);
    h = CALL("kernel32.dll", "FindFirstFileExW", PTR(W(q)), 1, PTR(fd), 0, 0, 0);
    CHECK(h != ~0ull, "FindFirstFileExW");
    int seen = 0, hidden = 0, dots = 0;
    for (int ok = h != ~0ull; ok; ok = (int)CALL("kernel32.dll", "FindNextFileW", h, PTR(fd))) {
        char name[300];
        u16 *wn = (u16 *)(fd + 44);
        size_t n = 0; while (wn[n]) n++;
        narrow(wn, n, name);
        if (!strcmp(name, "slot1.sav")) { seen++; CHECK(R32(fd + 32) == 10, "find data size %u", R32(fd + 32)); }
        if (!strcmp(name, ".hidden")) hidden = (R32(fd) & 2) != 0;
        if (!strcmp(name, ".") || !strcmp(name, "..")) dots++;
    }
    CHECK(g_err == 18, "FindNextFileW end: %d", g_err);
    CHECK(seen == 1 && hidden && dots == 2, "find saw slot1 %d, hidden %d, dots %d", seen, hidden, dots);
    CHECK(CALL("kernel32.dll", "FindClose", h) == 1, "FindClose");
    snprintf(q, sizeof q, "%s/saves/slot1.sav", root);
    h = CALL("kernel32.dll", "FindFirstFileExW", PTR(W(q)), 0, PTR(fd), 0, 0, 0);
    CHECK(h != ~0ull && R32(fd + 32) == 10, "FindFirstFileExW on one file");
    CHECK(CALL("kernel32.dll", "FindNextFileW", h, PTR(fd)) == 0 && g_err == 18, "one file: no more files");
    CALL("kernel32.dll", "FindClose", h);

    // ntdll: NtCreateFile on a directory, then NtQueryDirectoryFile in small pieces
    snprintf(q, sizeof q, "\\??\\%s\\saves", root);
    u16 *wq = W(q);
    size_t wn = 0; while (wq[wn]) wn++;
    u8 us[16] = {0}, oa[48] = {0}, iosb[16];
    W16(us, wn * 2); W16(us + 2, wn * 2); W64(us + 8, PTR(wq));
    W32(oa, 48); W64(oa + 16, PTR(us));
    u64 dh = 0;
    u64 st0 = CALL("ntdll.dll", "NtCreateFile", PTR(&dh), 0x100001, PTR(oa), PTR(iosb), 0, 0, 7, 1 /*FILE_OPEN*/, 0x4021, 0, 0);
    CHECK(st0 == 0 && dh, "NtCreateFile directory: %#llx", (unsigned long long)st0);
    u8 info[128];   // room for one or two entries per call: exercises the carried-over entry
    int names = 0, calls = 0;
    for (;;) {
        u64 s = CALL("ntdll.dll", "NtQueryDirectoryFile", dh, 0, 0, 0, PTR(iosb), PTR(info), sizeof info, 2, 0, 0, 0);
        if (s == 0x80000006ull) break;
        CHECK(s == 0, "NtQueryDirectoryFile status %#llx", (unsigned long long)s);
        if (s) break;
        calls++;
        for (u32 off = 0;;) {
            u8 *e = info + off;
            char name[300];
            narrow((u16 *)(e + 68), R32(e + 60) / 2, name);
            if (!strcmp(name, "slot1.sav")) CHECK(R64(e + 40) == 10 && R32(e + 56) == 0x20, "dir entry size/attributes");
            names++;
            if (!R32(e)) break;
            off += R32(e);
        }
    }
    CHECK(names == 4 && calls >= 2, "NtQueryDirectoryFile: %d names in %d calls", names, calls);
    CHECK(CALL("kernel32.dll", "CloseHandle", dh) == 1, "CloseHandle on a directory handle");
    // a directory opened by CreateFileW with FILE_FLAG_BACKUP_SEMANTICS, then enumerated
    snprintf(q, sizeof q, "%s/saves", root);
    dh = CALL("kernel32.dll", "CreateFileW", PTR(W(q)), 1, 7, 0, 3, 0x02000000, 0);
    CHECK(dh != ~0ull, "CreateFileW on a directory");
    u8 big[4096];
    CHECK(CALL("ntdll.dll", "NtQueryDirectoryFile", dh, 0, 0, 0, PTR(iosb), PTR(big), sizeof big, 2, 0, 0, 1) == 0,
          "NtQueryDirectoryFile on a CreateFileW handle");
    CALL("kernel32.dll", "CloseHandle", dh);
    CHECK(CALL("ntdll.dll", "RtlNtStatusToDosError", 0xC0000034u) == 2, "RtlNtStatusToDosError");

    // GetFullPathNameW (declared without W, CharSet.Unicode)
    u16 out[256];
    u64 n = CALL("kernel32.dll", "GetFullPathName", PTR(W("/a/./b/../c\\d")), 256, PTR(out), 0);
    char got[256];
    narrow(out, n, got);
    CHECK(!strcmp(got, "/a/c/d"), "GetFullPathName gave %s", got);
    CHECK(CALL("kernel32.dll", "GetFullPathNameW", PTR(W("/a/b")), 3, PTR(out), 0) == 5, "GetFullPathName needs 5");
    n = CALL("kernel32.dll", "GetFullPathNameW", PTR(W("/a/b/")), 256, PTR(out), 0);
    narrow(out, n, got);
    CHECK(!strcmp(got, "/a/b/"), "trailing separator kept: %s", got);

    // deleting
    snprintf(q, sizeof q, "%s/saves", root);
    CHECK(CALL("kernel32.dll", "RemoveDirectoryW", PTR(W(q))) == 0 && g_err == 145, "RemoveDirectoryW not empty: %d", g_err);
    CHECK(CALL("kernel32.dll", "DeleteFileW", PTR(W(q))) == 0 && g_err == 5, "DeleteFileW on a directory: %d", g_err);
    CHECK(CALL("kernel32.dll", "DeleteFileW", PTR(W(p))) == 1, "DeleteFileW");
    snprintf(q, sizeof q, "%s/saves/.hidden", root);
    CALL("kernel32.dll", "DeleteFileW", PTR(W(q)));
    snprintf(q, sizeof q, "%s/saves", root);
    CHECK(CALL("kernel32.dll", "RemoveDirectoryW", PTR(W(q))) == 1, "RemoveDirectoryW");

    // text
    u16 wbuf[16];
    CHECK(CALL("kernel32.dll", "MultiByteToWideChar", 65001, 0, PTR("h\xc3\xa9llo"), (u64)-1, 0, 0) == 6, "MultiByteToWideChar size");
    CHECK(CALL("kernel32.dll", "MultiByteToWideChar", 65001, 0, PTR("h\xc3\xa9llo"), (u64)-1, PTR(wbuf), 16) == 6 &&
          wbuf[1] == 0xE9 && wbuf[5] == 0, "MultiByteToWideChar");
    u16 msg[256];
    n = CALL("kernel32.dll", "FormatMessageW", 0x3200, 0, 2, 0, PTR(msg), 256, 0);
    narrow(msg, n, got);
    CHECK(strstr(got, "cannot find the file") != NULL, "FormatMessageW: %s", got);

    // time zone: Paris has DST from the last Sunday of March 02:00 to the last Sunday of October 03:00
    setenv("TZ", "Europe/Paris", 1);
    tzset();
    u8 tzi[172];
    u64 id = CALL("kernel32.dll", "GetTimeZoneInformationForYear", 2025, 0, PTR(tzi));
    CHECK(id == 1, "GetTimeZoneInformationForYear");
    CHECK((s32)R32(tzi) == -60 && (s32)R32(tzi + 168) == -60, "bias %d daylight bias %d", (s32)R32(tzi), (s32)R32(tzi + 168));
    CHECK(R16(tzi + 152 + 2) == 3 && R16(tzi + 152 + 4) == 0 && R16(tzi + 152 + 6) == 5 && R16(tzi + 152 + 8) == 2,
          "daylight rule %u/%u/%u %u:00", R16(tzi + 154), R16(tzi + 156), R16(tzi + 158), R16(tzi + 160));
    CHECK(R16(tzi + 68 + 2) == 10 && R16(tzi + 68 + 6) == 5 && R16(tzi + 68 + 8) == 3,
          "standard rule %u/%u/%u %u:00", R16(tzi + 70), R16(tzi + 72), R16(tzi + 74), R16(tzi + 76));
    setenv("TZ", "UTC", 1);
    tzset();
    CHECK(CALL("kernel32.dll", "GetTimeZoneInformation", PTR(tzi)) == 0 && R32(tzi) == 0, "UTC: no DST, bias 0");

    // resolution: system functions get stubs (shim or not), plugins go to the native resolver
    CHECK(rc_pinvoke_system("KERNEL32.dll", "CreateFileW") != 0, "kernel32 stub");
    CHECK(rc_pinvoke_system("api-ms-win-core-timezone-l1-1-0.dll", "GetDynamicTimeZoneInformation") != 0, "API set");
    u64 m1 = rc_pinvoke_system("kernel32.dll", "Beep"), m2 = rc_pinvoke_system("kernel32", "Beep");
    CHECK(m1 && m1 == m2, "one stub per missing function");
    CHECK(rc_pinvoke_system("fmodstudio", "FMOD_System_Create") == 0, "plugins are not system libraries");
    CHECK(CALL("advapi32.dll", "RegOpenKeyExW", 0x80000002u, PTR(W("SOFTWARE")), 0, 0x20019, PTR(&h)) == 2, "registry is empty");

    rmdir(root);

    // plugins with a Mac build: libtplug.dylib from $RC_PLUGIN_DIR, thunks from plugin_cases.jsonl
    if (&rc_pinvoke_count) plugin_checks();
    printf("pinvoke shims: %s\n", fails ? "FAIL" : "ok");
    return fails != 0;
}
