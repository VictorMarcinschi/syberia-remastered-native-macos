// Host implementations of the Windows system functions the game's class
// library calls through P/Invoke (ABI bridge, guest -> host).
//
// The game's .NET class library was compiled for Windows, so parts of it
// (random seeds, file system, time zone, console) P/Invoke into kernel32,
// ntdll, bcrypt, advapi32... Translated code resolves those through
// rc_codegen_resolve_pinvoke (rc_il2cpp.cpp), which asks rc_pinvoke_system()
// here first. A system function gets a host stub that runs the shim below
// with the guest's registers: Windows x64 arguments, UTF-16 strings, Windows
// structures. A system function with no shim gets a stub that fails with
// ERROR_CALL_NOT_IMPLEMENTED, so the managed caller sees an error code rather
// than DllNotFoundException.
//
// A plugin with a Mac build (FMOD Studio, which the user provides at setup)
// is found as lib<module>.dylib next to the game library (or in
// $RC_PLUGIN_DIR): rc_pinvoke_plugin() dlsyms the entry point and hands out a
// host stub running the typed thunk recomp/pinvokes.py generated for its
// signature (rc_pinvokes.c). Other plugins go to the native resolver.
//
// Conventions:
//   - paths: "\\?\" and "\??\" prefixes and a drive letter are dropped, and
//     '\' becomes '/'. A backslash in a Mac file name is not representable.
//   - errors: managed code reads the last error from errno right after the
//     call (il2cpp_codegen_marshal_store_last_error -> os::LastError, POSIX),
//     so a shim sets errno to the Win32 error code as its last step.
//   - handles: files, directories and find searches live in a small table;
//     a HANDLE is 0x100000 + 4 * index.
// Our code; no game data.
#include "rc_runtime.h"
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

// ---- Win32 constants ----------------------------------------------------------
enum {
    ERROR_SUCCESS = 0, ERROR_INVALID_FUNCTION = 1, ERROR_FILE_NOT_FOUND = 2, ERROR_PATH_NOT_FOUND = 3,
    ERROR_TOO_MANY_OPEN_FILES = 4, ERROR_ACCESS_DENIED = 5, ERROR_INVALID_HANDLE = 6, ERROR_NOT_ENOUGH_MEMORY = 8,
    ERROR_WRITE_PROTECT = 19, ERROR_SHARING_VIOLATION = 32, ERROR_NO_MORE_FILES = 18, ERROR_NOT_SUPPORTED = 50,
    ERROR_FILE_EXISTS = 80, ERROR_INVALID_PARAMETER = 87, ERROR_DISK_FULL = 112, ERROR_CALL_NOT_IMPLEMENTED = 120,
    ERROR_INSUFFICIENT_BUFFER = 122, ERROR_MOD_NOT_FOUND = 126, ERROR_DIR_NOT_EMPTY = 145, ERROR_BUSY = 170,
    ERROR_ALREADY_EXISTS = 183, ERROR_FILENAME_EXCED_RANGE = 206, ERROR_NO_MORE_ITEMS = 259,
    ERROR_DIRECTORY = 267, ERROR_NOT_A_REPARSE_POINT = 4390,
};
#define STATUS_SUCCESS                0x00000000u
#define STATUS_NO_MORE_FILES          0x80000006u
#define STATUS_INVALID_HANDLE         0xC0000008u
#define STATUS_INVALID_PARAMETER      0xC000000Du
#define STATUS_NO_SUCH_FILE           0xC000000Fu
#define STATUS_BUFFER_TOO_SMALL       0xC0000023u
#define STATUS_ACCESS_DENIED          0xC0000022u
#define STATUS_OBJECT_NAME_COLLISION  0xC0000035u
#define STATUS_OBJECT_NAME_NOT_FOUND  0xC0000034u
#define STATUS_OBJECT_PATH_NOT_FOUND  0xC000003Au
#define STATUS_NOT_A_DIRECTORY        0xC0000103u
#define STATUS_FILE_IS_A_DIRECTORY    0xC00000BAu
#define STATUS_NOT_IMPLEMENTED        0xC0000002u
#define STATUS_TOO_MANY_OPENED_FILES  0xC000011Fu

#define FILE_ATTRIBUTE_READONLY  0x01
#define FILE_ATTRIBUTE_HIDDEN    0x02
#define FILE_ATTRIBUTE_DIRECTORY 0x10
#define FILE_ATTRIBUTE_ARCHIVE   0x20
#define INVALID_FILE_ATTRIBUTES  0xFFFFFFFFu
#define INVALID_HANDLE_VALUE     (~0ull)

// ---- arguments ----------------------------------------------------------------
// Windows x64: rcx rdx r8 r9, then the stack above the 32-byte shadow space.
static u64 arg(Ctx *c, int i) {
    static const int reg[4] = {1, 2, 8, 9};
    return i < 4 ? c->r[reg[i]] : R64(c->r[4] + 8 + 8 * (u64)i);
}
#define P(i) ((void *)(uintptr_t)arg(c, i))
static void ret(Ctx *c, u64 v, u32 err) {
    c->r[0] = v;
    errno = (int)err;   // last: the caller stores it as the last Win32 error
}

static u32 win32_of_errno(int e) {
    switch (e) {
    case 0: return ERROR_SUCCESS;
    case ENOENT: return ERROR_FILE_NOT_FOUND;
    case ENOTDIR: return ERROR_PATH_NOT_FOUND;
    case EACCES: case EPERM: case EISDIR: return ERROR_ACCESS_DENIED;
    case EEXIST: return ERROR_ALREADY_EXISTS;
    case ENOTEMPTY: return ERROR_DIR_NOT_EMPTY;
    case EBUSY: return ERROR_BUSY;
    case ENAMETOOLONG: return ERROR_FILENAME_EXCED_RANGE;
    case EINVAL: return ERROR_INVALID_PARAMETER;
    case ENOSPC: return ERROR_DISK_FULL;
    case EMFILE: case ENFILE: return ERROR_TOO_MANY_OPEN_FILES;
    case EROFS: return ERROR_WRITE_PROTECT;
    case ENOMEM: return ERROR_NOT_ENOUGH_MEMORY;
    case EBADF: return ERROR_INVALID_HANDLE;
    default: return ERROR_ACCESS_DENIED;
    }
}

// ENOENT on a path whose parent is missing is ERROR_PATH_NOT_FOUND on Windows
static u32 win32_of_path_errno(int e, const char *path) {
    if (e != ENOENT) return win32_of_errno(e);
    char *dup = strdup(path), *slash = strrchr(dup, '/');
    u32 r = ERROR_FILE_NOT_FOUND;
    if (slash && slash != dup) {
        *slash = 0;
        struct stat st;
        if (stat(dup, &st) != 0 || !S_ISDIR(st.st_mode)) r = ERROR_PATH_NOT_FOUND;
    }
    free(dup);
    return r;
}

static u32 ntstatus_of_errno(int e) {
    switch (e) {
    case 0: return STATUS_SUCCESS;
    case ENOENT: return STATUS_OBJECT_NAME_NOT_FOUND;
    case ENOTDIR: return STATUS_NOT_A_DIRECTORY;
    case EISDIR: return STATUS_FILE_IS_A_DIRECTORY;
    case EEXIST: return STATUS_OBJECT_NAME_COLLISION;
    case EMFILE: case ENFILE: return STATUS_TOO_MANY_OPENED_FILES;
    case EINVAL: return STATUS_INVALID_PARAMETER;
    default: return STATUS_ACCESS_DENIED;
    }
}

// ---- strings ------------------------------------------------------------------
static size_t wlen(const u16 *s) { size_t n = 0; while (s[n]) n++; return n; }

// UTF-16 (n code units) -> malloc'd UTF-8
static char *utf8_of(const u16 *s, size_t n) {
    char *o = malloc(n * 3 + 1), *p = o;
    for (size_t i = 0; i < n; i++) {
        u32 ch = s[i];
        if (ch >= 0xD800 && ch < 0xDC00 && i + 1 < n && s[i + 1] >= 0xDC00 && s[i + 1] < 0xE000)
            ch = 0x10000 + ((ch - 0xD800) << 10) + (s[++i] - 0xDC00);
        if (ch < 0x80) *p++ = (char)ch;
        else if (ch < 0x800) { *p++ = (char)(0xC0 | ch >> 6); *p++ = (char)(0x80 | (ch & 0x3F)); }
        else if (ch < 0x10000) { *p++ = (char)(0xE0 | ch >> 12); *p++ = (char)(0x80 | (ch >> 6 & 0x3F)); *p++ = (char)(0x80 | (ch & 0x3F)); }
        else { *p++ = (char)(0xF0 | ch >> 18); *p++ = (char)(0x80 | (ch >> 12 & 0x3F)); *p++ = (char)(0x80 | (ch >> 6 & 0x3F)); *p++ = (char)(0x80 | (ch & 0x3F)); }
    }
    *p = 0;
    return o;
}

// UTF-8 -> UTF-16 into out[cap]; returns code units written (no NUL), or the
// count needed when out is NULL. Invalid bytes are taken as Latin-1.
static size_t utf16_of(const char *s, size_t n, u16 *out, size_t cap) {
    size_t k = 0;
    for (size_t i = 0; i < n;) {
        u8 b = (u8)s[i];
        u32 ch = b; int len = 1;
        if (b >= 0xF0 && i + 3 < n + 0 && (s[i + 1] & 0xC0) == 0x80 && (s[i + 2] & 0xC0) == 0x80 && (s[i + 3] & 0xC0) == 0x80) {
            ch = (u32)(b & 7) << 18 | (u32)(s[i + 1] & 0x3F) << 12 | (u32)(s[i + 2] & 0x3F) << 6 | (s[i + 3] & 0x3F); len = 4;
        } else if (b >= 0xE0 && i + 2 < n && (s[i + 1] & 0xC0) == 0x80 && (s[i + 2] & 0xC0) == 0x80) {
            ch = (u32)(b & 0xF) << 12 | (u32)(s[i + 1] & 0x3F) << 6 | (s[i + 2] & 0x3F); len = 3;
        } else if (b >= 0xC0 && i + 1 < n && (s[i + 1] & 0xC0) == 0x80) {
            ch = (u32)(b & 0x1F) << 6 | (s[i + 1] & 0x3F); len = 2;
        }
        i += len;
        if (ch >= 0x10000) {
            if (out && k + 1 < cap) { out[k] = (u16)(0xD800 + ((ch - 0x10000) >> 10)); out[k + 1] = (u16)(0xDC00 + ((ch - 0x10000) & 0x3FF)); }
            k += 2;
        } else {
            if (out && k < cap) out[k] = (u16)ch;
            k++;
        }
    }
    return k;
}

// Windows path (n code units) -> malloc'd POSIX path
static char *path_of(const u16 *w, size_t n) {
    char *s = utf8_of(w, n), *p = s;
    if (!strncmp(p, "\\\\?\\", 4) || !strncmp(p, "\\??\\", 4) || !strncmp(p, "\\\\.\\", 4)) p += 4;
    if (((p[0] | 0x20) >= 'a' && (p[0] | 0x20) <= 'z') && p[1] == ':') p += 2;   // drive letter
    for (char *q = p; *q; q++) if (*q == '\\') *q = '/';
    if (p != s) memmove(s, p, strlen(p) + 1);
    return s;
}
static char *wpath(const void *w) { return w ? path_of(w, wlen(w)) : strdup(""); }

// ---- time ---------------------------------------------------------------------
static u64 filetime_of(struct timespec t) {   // 100 ns ticks since 1601
    return ((u64)t.tv_sec + 11644473600ull) * 10000000ull + (u64)t.tv_nsec / 100;
}
static void put_filetime(u8 *p, struct timespec t) { u64 v = filetime_of(t); W32(p, (u32)v); W32(p + 4, (u32)(v >> 32)); }

static u32 attributes_of(const struct stat *st, const char *name) {
    u32 a = 0;
    if (S_ISDIR(st->st_mode)) a |= FILE_ATTRIBUTE_DIRECTORY;
    if (!(st->st_mode & 0222)) a |= FILE_ATTRIBUTE_READONLY;
    const char *base = name ? strrchr(name, '/') : NULL;
    base = base ? base + 1 : name;
    if (base && base[0] == '.' && strcmp(base, ".") && strcmp(base, "..")) a |= FILE_ATTRIBUTE_HIDDEN;
    if (!(a & FILE_ATTRIBUTE_DIRECTORY)) a |= FILE_ATTRIBUTE_ARCHIVE;   // as Windows marks new and changed files
    return a;
}

// ---- handles ------------------------------------------------------------------
enum { H_FREE, H_FILE, H_DIR, H_FIND, H_STD };
typedef struct Handle {
    int kind;
    int fd;              // H_FILE, H_DIR
    DIR *dir;            // H_DIR (NtQueryDirectoryFile), H_FIND
    char *path;          // H_DIR, H_FIND: the directory
    char *pattern;       // H_FIND
    struct dirent pending; int has_pending;   // an entry that did not fit last time
} Handle;
#define MAX_HANDLES 4096
#define HANDLE_BASE 0x100000ull
static Handle g_h[MAX_HANDLES];
static pthread_mutex_t g_hlock = PTHREAD_MUTEX_INITIALIZER;

static u64 handle_new(Handle h) {
    pthread_mutex_lock(&g_hlock);
    for (int i = 0; i < MAX_HANDLES; i++)
        if (g_h[i].kind == H_FREE) {
            g_h[i] = h;
            pthread_mutex_unlock(&g_hlock);
            return HANDLE_BASE + 4ull * (u64)i;
        }
    pthread_mutex_unlock(&g_hlock);
    return 0;
}
static Handle *handle_get(u64 v, int kind) {
    if (v < HANDLE_BASE || (v - HANDLE_BASE) % 4) return NULL;
    u64 i = (v - HANDLE_BASE) / 4;
    if (i >= MAX_HANDLES || g_h[i].kind == H_FREE || (kind && g_h[i].kind != kind)) return NULL;
    return &g_h[i];
}
static int handle_close(u64 v) {
    Handle *h = handle_get(v, 0);
    if (!h) return 0;
    if (h->kind == H_STD) return 1;   // the process's own streams stay open
    if (h->dir) closedir(h->dir);     // its own descriptor (fdopendir of a dup, or opendir)
    if (h->fd >= 0) close(h->fd);
    free(h->path); free(h->pattern);
    pthread_mutex_lock(&g_hlock);
    memset(h, 0, sizeof *h);
    pthread_mutex_unlock(&g_hlock);
    return 1;
}

// ---- bcrypt -------------------------------------------------------------------
// NTSTATUS BCryptGenRandom(BCRYPT_ALG_HANDLE, PUCHAR pbBuffer, ULONG cbBuffer, ULONG dwFlags)
static void s_BCryptGenRandom(Ctx *c, void *d) {
    (void)d;
    if (arg(c, 2)) arc4random_buf(P(1), (size_t)(u32)arg(c, 2));
    ret(c, STATUS_SUCCESS, 0);
}

// ---- kernel32: files and directories ------------------------------------------
// BOOL GetFileAttributesExW(LPCWSTR, GET_FILEEX_INFO_LEVELS, WIN32_FILE_ATTRIBUTE_DATA*)
static void s_GetFileAttributesExW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    struct stat st;
    if (stat(p, &st) != 0) { u32 e = win32_of_path_errno(errno, p); free(p); ret(c, 0, e); return; }
    u8 *o = P(2);
    W32(o, attributes_of(&st, p));
    put_filetime(o + 4, st.st_birthtimespec);
    put_filetime(o + 12, st.st_atimespec);
    put_filetime(o + 20, st.st_mtimespec);
    u64 size = S_ISDIR(st.st_mode) ? 0 : (u64)st.st_size;
    W32(o + 28, (u32)(size >> 32));
    W32(o + 32, (u32)size);
    free(p);
    ret(c, 1, 0);
}

// DWORD GetFileAttributesW(LPCWSTR)
static void s_GetFileAttributesW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    struct stat st;
    if (stat(p, &st) != 0) { u32 e = win32_of_path_errno(errno, p); free(p); ret(c, INVALID_FILE_ATTRIBUTES, e); return; }
    u32 a = attributes_of(&st, p);
    free(p);
    ret(c, a, 0);
}

// BOOL CreateDirectoryW(LPCWSTR, LPSECURITY_ATTRIBUTES)
static void s_CreateDirectoryW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    int ok = mkdir(p, 0777) == 0;
    u32 e = ok ? 0 : win32_of_path_errno(errno, p);
    free(p);
    ret(c, ok, e);
}

// BOOL RemoveDirectoryW(LPCWSTR)
static void s_RemoveDirectoryW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    int ok = rmdir(p) == 0;
    u32 e = ok ? 0 : (errno == ENOTDIR ? ERROR_DIRECTORY : win32_of_path_errno(errno, p));
    free(p);
    ret(c, ok, e);
}

// BOOL DeleteFileW(LPCWSTR)
static void s_DeleteFileW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    struct stat st;
    int ok = 0; u32 e;
    if (lstat(p, &st) == 0 && S_ISDIR(st.st_mode)) e = ERROR_ACCESS_DENIED;
    else if (unlink(p) == 0) { ok = 1; e = 0; }
    else e = win32_of_path_errno(errno, p);
    free(p);
    ret(c, ok, e);
}

// HANDLE CreateFileW(LPCWSTR, DWORD access, DWORD share, LPSECURITY_ATTRIBUTES,
//                    DWORD disposition, DWORD flagsAndAttributes, HANDLE template)
static void s_CreateFileW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    u32 access = (u32)arg(c, 1), disp = (u32)arg(c, 4), flags = (u32)arg(c, 5);
    struct stat st;
    int exists = stat(p, &st) == 0;
    if (exists && S_ISDIR(st.st_mode)) {
        if (!(flags & 0x02000000)) { free(p); ret(c, INVALID_HANDLE_VALUE, ERROR_ACCESS_DENIED); return; }   // no BACKUP_SEMANTICS
        int fd = open(p, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (fd < 0) { u32 e = win32_of_path_errno(errno, p); free(p); ret(c, INVALID_HANDLE_VALUE, e); return; }
        Handle h = {.kind = H_FILE, .fd = fd, .path = p};
        ret(c, handle_new(h), 0);
        return;
    }
    int write = (access & (0x40000000u | 0x10000000u | 0x2u | 0x4u)) != 0;   // GENERIC_WRITE/ALL, FILE_WRITE_DATA/APPEND
    int read = (access & (0x80000000u | 0x10000000u | 0x1u)) != 0 || !write;
    int of = (read && write) ? O_RDWR : write ? O_WRONLY : O_RDONLY;
    u32 created_err = 0;
    switch (disp) {
    case 1: of |= O_CREAT | O_EXCL; break;                                   // CREATE_NEW
    case 2: of |= O_CREAT | O_TRUNC; if (exists) created_err = ERROR_ALREADY_EXISTS; break;   // CREATE_ALWAYS
    case 3: break;                                                           // OPEN_EXISTING
    case 4: of |= O_CREAT; if (exists) created_err = ERROR_ALREADY_EXISTS; break;   // OPEN_ALWAYS
    case 5: of |= O_TRUNC; break;                                            // TRUNCATE_EXISTING
    default: free(p); ret(c, INVALID_HANDLE_VALUE, ERROR_INVALID_PARAMETER); return;
    }
    if ((of & O_TRUNC) && !(of & (O_WRONLY | O_RDWR))) of = (of & ~O_RDONLY) | O_RDWR;
    int fd = open(p, of | O_CLOEXEC, 0666);
    if (fd < 0) {
        u32 e = errno == EEXIST ? ERROR_FILE_EXISTS : win32_of_path_errno(errno, p);
        free(p);
        ret(c, INVALID_HANDLE_VALUE, e);
        return;
    }
    Handle h = {.kind = H_FILE, .fd = fd, .path = p};
    ret(c, handle_new(h), created_err);
}

// BOOL CloseHandle(HANDLE)
static void s_CloseHandle(Ctx *c, void *d) {
    (void)d;
    int ok = handle_close(arg(c, 0));
    ret(c, ok, ok ? 0 : ERROR_INVALID_HANDLE);
}

// BOOL GetFileInformationByHandleEx(HANDLE, FILE_INFO_BY_HANDLE_CLASS, LPVOID, DWORD)
static void s_GetFileInformationByHandleEx(Ctx *c, void *d) {
    (void)d;
    Handle *h = handle_get(arg(c, 0), H_FILE);
    if (!h) { ret(c, 0, ERROR_INVALID_HANDLE); return; }
    u32 cls = (u32)arg(c, 1), size = (u32)arg(c, 3);
    u8 *o = P(2);
    struct stat st;
    if (fstat(h->fd, &st) != 0) { ret(c, 0, win32_of_errno(errno)); return; }
    if (cls == 0) {          // FileBasicInfo: 4 LARGE_INTEGER times, DWORD attributes
        if (size < 40) { ret(c, 0, ERROR_INSUFFICIENT_BUFFER); return; }
        W64(o, filetime_of(st.st_birthtimespec));
        W64(o + 8, filetime_of(st.st_atimespec));
        W64(o + 16, filetime_of(st.st_mtimespec));
        W64(o + 24, filetime_of(st.st_ctimespec));
        W32(o + 32, attributes_of(&st, h->path));
        ret(c, 1, 0);
    } else if (cls == 1) {   // FileStandardInfo: AllocationSize, EndOfFile, NumberOfLinks, DeletePending, Directory
        if (size < 24) { ret(c, 0, ERROR_INSUFFICIENT_BUFFER); return; }
        W64(o, (u64)st.st_blocks * 512);
        W64(o + 8, S_ISDIR(st.st_mode) ? 0 : (u64)st.st_size);
        W32(o + 16, (u32)st.st_nlink);
        W8(o + 20, 0);
        W8(o + 21, S_ISDIR(st.st_mode) ? 1 : 0);
        ret(c, 1, 0);
    } else {
        ret(c, 0, ERROR_INVALID_PARAMETER);
    }
}

// DWORD GetFullPathNameW(LPCWSTR, DWORD nBufferLength, LPWSTR lpBuffer, LPWSTR *lpFilePart)
static void s_GetFullPathNameW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    if (!*p) { free(p); ret(c, 0, ERROR_INVALID_PARAMETER); return; }
    char *full;
    if (p[0] == '/') full = strdup(p);
    else {
        char cwd[4096];
        if (!getcwd(cwd, sizeof cwd)) strcpy(cwd, "/");
        full = malloc(strlen(cwd) + strlen(p) + 2);
        sprintf(full, "%s/%s", cwd, p);
    }
    free(p);
    // collapse "//", "/./" and "/x/../" as Windows does; keep a trailing separator
    size_t fl = strlen(full);
    int trailing = fl > 1 && full[fl - 1] == '/';
    char *out = malloc(fl + 2), *w = out;
    for (char *seg = strtok(full, "/"); seg; seg = strtok(NULL, "/")) {
        if (!strcmp(seg, ".")) continue;
        if (!strcmp(seg, "..")) { while (w > out && *--w != '/') {} *w = 0; continue; }
        *w++ = '/';
        size_t n = strlen(seg);
        memcpy(w, seg, n);
        w += n;
    }
    if (w == out || trailing) *w++ = '/';
    *w = 0;
    free(full);
    size_t need = utf16_of(out, strlen(out), NULL, 0);
    u32 cap = (u32)arg(c, 1);
    u16 *buf = P(2);
    if (need + 1 > cap) { free(out); ret(c, need + 1, 0); return; }
    utf16_of(out, strlen(out), buf, need);
    buf[need] = 0;
    if (arg(c, 3)) {         // lpFilePart: after the last separator, or NULL for a directory
        size_t last = need;
        while (last > 0 && buf[last - 1] != '/') last--;
        W64(arg(c, 3), last < need ? (u64)(uintptr_t)(buf + last) : 0);
    }
    free(out);
    ret(c, need, 0);
}

// ---- kernel32: FindFirstFileExW / FindNextFileW / FindClose ---------------------
// WIN32_FIND_DATAW: attributes, 3 FILETIMEs, size high/low, 2 reserved,
// cFileName[260], cAlternateFileName[14] (592 bytes)
static int fill_find_data(u8 *o, const char *dir, const char *name) {
    char *full = malloc(strlen(dir) + strlen(name) + 2);
    sprintf(full, "%s/%s", dir, name);
    struct stat st;
    int ok = stat(full, &st) == 0 || lstat(full, &st) == 0;
    free(full);
    if (!ok) return 0;
    memset(o, 0, 592);
    W32(o, attributes_of(&st, name));
    put_filetime(o + 4, st.st_birthtimespec);
    put_filetime(o + 12, st.st_atimespec);
    put_filetime(o + 20, st.st_mtimespec);
    u64 size = S_ISDIR(st.st_mode) ? 0 : (u64)st.st_size;
    W32(o + 28, (u32)(size >> 32));
    W32(o + 32, (u32)size);
    u16 *fname = (u16 *)(o + 44);
    size_t n = utf16_of(name, strlen(name), fname, 259);
    fname[n < 259 ? n : 259] = 0;
    return 1;
}

static int find_next(Handle *h, u8 *o) {
    struct dirent *e;
    while ((e = readdir(h->dir))) {
        if (fnmatch(h->pattern, e->d_name, FNM_CASEFOLD) == 0 && fill_find_data(o, h->path, e->d_name)) return 1;
    }
    return 0;
}

// HANDLE FindFirstFileExW(LPCWSTR, FINDEX_INFO_LEVELS, LPVOID, FINDEX_SEARCH_OPS, LPVOID, DWORD)
static void s_FindFirstFileExW(Ctx *c, void *d) {
    (void)d;
    char *p = wpath(P(0));
    char *slash = strrchr(p, '/');
    char *dir = slash ? strndup(p, (size_t)(slash - p)) : strdup(".");
    if (!*dir) { free(dir); dir = strdup("/"); }
    char *pat = strdup(slash ? slash + 1 : p);
    free(p);
    u8 *o = P(2);
    if (!*pat) { free(dir); free(pat); ret(c, INVALID_HANDLE_VALUE, ERROR_FILE_NOT_FOUND); return; }
    if (!strpbrk(pat, "*?")) {   // one file: no search to keep
        int ok = fill_find_data(o, dir, pat);
        struct stat st;
        u32 e = ok ? 0 : (stat(dir, &st) == 0 ? ERROR_FILE_NOT_FOUND : ERROR_PATH_NOT_FOUND);
        if (!ok) { free(dir); free(pat); ret(c, INVALID_HANDLE_VALUE, e); return; }
        Handle h = {.kind = H_FIND, .fd = -1, .path = dir, .pattern = pat};   // FindNextFileW: no more files
        ret(c, handle_new(h), 0);
        return;
    }
    if (!strcmp(pat, "*.*")) { free(pat); pat = strdup("*"); }
    DIR *dd = opendir(dir);
    if (!dd) { u32 e = errno == ENOENT ? ERROR_PATH_NOT_FOUND : win32_of_errno(errno); free(dir); free(pat); ret(c, INVALID_HANDLE_VALUE, e); return; }
    Handle h = {.kind = H_FIND, .fd = -1, .dir = dd, .path = dir, .pattern = pat};
    if (!find_next(&h, o)) { closedir(dd); free(dir); free(pat); ret(c, INVALID_HANDLE_VALUE, ERROR_FILE_NOT_FOUND); return; }
    ret(c, handle_new(h), 0);
}

// BOOL FindNextFileW(HANDLE, LPWIN32_FIND_DATAW)
static void s_FindNextFileW(Ctx *c, void *d) {
    (void)d;
    Handle *h = handle_get(arg(c, 0), H_FIND);
    if (!h) { ret(c, 0, ERROR_INVALID_HANDLE); return; }
    if (!h->dir || !find_next(h, P(1))) { ret(c, 0, ERROR_NO_MORE_FILES); return; }
    ret(c, 1, 0);
}

// BOOL FindClose(HANDLE)
static void s_FindClose(Ctx *c, void *d) {
    (void)d;
    int ok = handle_get(arg(c, 0), H_FIND) && handle_close(arg(c, 0));
    ret(c, ok, ok ? 0 : ERROR_INVALID_HANDLE);
}

// ---- ntdll: directory enumeration (System.IO.Enumeration) -----------------------
// OBJECT_ATTRIBUTES: Length, RootDirectory @8, ObjectName @16 (UNICODE_STRING*)
// UNICODE_STRING: Length (bytes) @0, Buffer @8
static char *object_path(u64 oa) {
    if (!oa) return NULL;
    u64 us = R64(oa + 16), root = R64(oa + 8);
    char *name = us ? path_of((const u16 *)(uintptr_t)R64(us + 8), R16(us) / 2) : strdup("");
    if (!root || name[0] == '/') return name;
    Handle *h = handle_get(root, 0);
    if (!h || !h->path) { free(name); return NULL; }
    char *full = malloc(strlen(h->path) + strlen(name) + 2);
    sprintf(full, "%s/%s", h->path, name);
    free(name);
    return full;
}

static void io_status(u64 iosb, u32 status, u64 info) {
    if (!iosb) return;
    W64(iosb, status);
    W64(iosb + 8, info);
}

// NTSTATUS NtCreateFile(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES, PIO_STATUS_BLOCK,
//   PLARGE_INTEGER AllocationSize, ULONG FileAttributes, ULONG ShareAccess,
//   ULONG CreateDisposition, ULONG CreateOptions, PVOID EaBuffer, ULONG EaLength)
static void s_NtCreateFile(Ctx *c, void *d) {
    (void)d;
    char *p = object_path(arg(c, 2));
    u64 iosb = arg(c, 3);
    u32 disp = (u32)arg(c, 7), opts = (u32)arg(c, 8);
    if (!p) { io_status(iosb, STATUS_INVALID_HANDLE, 0); ret(c, STATUS_INVALID_HANDLE, 0); return; }
    struct stat st;
    int exists = stat(p, &st) == 0;
    if ((opts & 1) || (exists && S_ISDIR(st.st_mode))) {   // FILE_DIRECTORY_FILE
        if (!exists && (disp == 2 || disp == 3)) {         // FILE_CREATE, FILE_OPEN_IF
            if (mkdir(p, 0777) != 0) { u32 s = ntstatus_of_errno(errno); free(p); io_status(iosb, s, 0); ret(c, s, 0); return; }
        } else if (!exists) {
            u32 s = win32_of_path_errno(ENOENT, p) == ERROR_PATH_NOT_FOUND ? STATUS_OBJECT_PATH_NOT_FOUND : STATUS_OBJECT_NAME_NOT_FOUND;
            free(p); io_status(iosb, s, 0); ret(c, s, 0); return;
        } else if (!S_ISDIR(st.st_mode)) {
            free(p); io_status(iosb, STATUS_NOT_A_DIRECTORY, 0); ret(c, STATUS_NOT_A_DIRECTORY, 0); return;
        }
        DIR *dd = opendir(p);
        if (!dd) { u32 s = ntstatus_of_errno(errno); free(p); io_status(iosb, s, 0); ret(c, s, 0); return; }
        Handle h = {.kind = H_DIR, .fd = -1, .dir = dd, .path = p};
        W64(arg(c, 0), handle_new(h));
        io_status(iosb, STATUS_SUCCESS, 1);   // FILE_OPENED
        ret(c, STATUS_SUCCESS, 0);
        return;
    }
    int of = O_RDONLY;
    switch (disp) {
    case 0: case 5: of = O_RDWR | O_CREAT | O_TRUNC; break;   // FILE_SUPERSEDE, FILE_OVERWRITE_IF
    case 1: break;                                            // FILE_OPEN
    case 2: of = O_RDWR | O_CREAT | O_EXCL; break;            // FILE_CREATE
    case 3: of = O_RDWR | O_CREAT; break;                     // FILE_OPEN_IF
    case 4: of = O_RDWR | O_TRUNC; break;                     // FILE_OVERWRITE
    }
    int fd = open(p, of | O_CLOEXEC, 0666);
    if (fd < 0) { u32 s = ntstatus_of_errno(errno); free(p); io_status(iosb, s, 0); ret(c, s, 0); return; }
    Handle h = {.kind = H_FILE, .fd = fd, .path = p};
    W64(arg(c, 0), handle_new(h));
    io_status(iosb, STATUS_SUCCESS, exists ? 1 : 2);   // FILE_OPENED / FILE_CREATED
    ret(c, STATUS_SUCCESS, 0);
}

// NTSTATUS NtQueryDirectoryFile(HANDLE, HANDLE Event, PIO_APC_ROUTINE, PVOID ApcContext,
//   PIO_STATUS_BLOCK, PVOID FileInformation, ULONG Length, FILE_INFORMATION_CLASS,
//   BOOLEAN ReturnSingleEntry, PUNICODE_STRING FileName, BOOLEAN RestartScan)
// Classes: FileDirectoryInformation (1, name at 64), FileFullDirectoryInformation (2, at 68).
static void s_NtQueryDirectoryFile(Ctx *c, void *d) {
    (void)d;
    Handle *h = handle_get(arg(c, 0), 0);
    if (h && h->kind == H_FILE && !h->dir) {   // a directory opened by CreateFileW (backup semantics)
        int fd = dup(h->fd);
        if (fd >= 0 && !(h->dir = fdopendir(fd))) close(fd);
    }
    if (h && !h->dir) h = NULL;
    u64 iosb = arg(c, 4);
    u8 *buf = P(5);
    u32 len = (u32)arg(c, 6), cls = (u32)arg(c, 7);
    int single = (u8)arg(c, 8), restart = (u8)arg(c, 10);
    u64 fname = arg(c, 9);
    if (!h) { io_status(iosb, STATUS_INVALID_HANDLE, 0); ret(c, STATUS_INVALID_HANDLE, 0); return; }
    if (cls != 1 && cls != 2) { io_status(iosb, STATUS_INVALID_PARAMETER, 0); ret(c, STATUS_INVALID_PARAMETER, 0); return; }
    u32 name_off = cls == 1 ? 64 : 68;
    char *pat = fname ? utf8_of((const u16 *)(uintptr_t)R64(fname + 8), R16(fname) / 2) : NULL;
    if (restart) { rewinddir(h->dir); h->has_pending = 0; }
    u32 used = 0, last = 0, count = 0;
    for (;;) {
        struct dirent ent;
        if (h->has_pending) { ent = h->pending; h->has_pending = 0; }
        else {
            struct dirent *e = readdir(h->dir);
            if (!e) break;
            ent = *e;
        }
        if (pat && strcmp(pat, "*") && fnmatch(pat, ent.d_name, FNM_CASEFOLD) != 0) continue;
        size_t wn = utf16_of(ent.d_name, strlen(ent.d_name), NULL, 0);
        u32 need = (name_off + (u32)wn * 2 + 7) & ~7u;
        if (used + name_off + wn * 2 > len) {   // does not fit: keep it for the next call
            h->pending = ent; h->has_pending = 1;
            break;
        }
        char *full = malloc(strlen(h->path) + strlen(ent.d_name) + 2);
        sprintf(full, "%s/%s", h->path, ent.d_name);
        struct stat st;
        int ok = stat(full, &st) == 0 || lstat(full, &st) == 0;
        free(full);
        if (!ok) continue;
        u8 *o = buf + used;
        memset(o, 0, name_off);
        W64(o + 8, filetime_of(st.st_birthtimespec));
        W64(o + 16, filetime_of(st.st_atimespec));
        W64(o + 24, filetime_of(st.st_mtimespec));
        W64(o + 32, filetime_of(st.st_ctimespec));
        W64(o + 40, S_ISDIR(st.st_mode) ? 0 : (u64)st.st_size);
        W64(o + 48, (u64)st.st_blocks * 512);
        W32(o + 56, attributes_of(&st, ent.d_name));
        W32(o + 60, (u32)wn * 2);
        utf16_of(ent.d_name, strlen(ent.d_name), (u16 *)(o + name_off), wn);
        if (count) W32(buf + last, used - last);   // NextEntryOffset of the previous entry
        last = used;
        used += need;
        count++;
        if (single) break;
    }
    free(pat);
    if (!count) {
        u32 s = h->has_pending ? STATUS_BUFFER_TOO_SMALL : STATUS_NO_MORE_FILES;
        io_status(iosb, s, 0);
        ret(c, s, 0);
        return;
    }
    io_status(iosb, STATUS_SUCCESS, used);
    ret(c, STATUS_SUCCESS, 0);
}

// NTSTATUS NtClose(HANDLE)
static void s_NtClose(Ctx *c, void *d) {
    (void)d;
    ret(c, handle_close(arg(c, 0)) ? STATUS_SUCCESS : STATUS_INVALID_HANDLE, 0);
}

// ULONG RtlNtStatusToDosError(NTSTATUS)
static void s_RtlNtStatusToDosError(Ctx *c, void *d) {
    (void)d;
    u32 s = (u32)arg(c, 0), r;
    switch (s) {
    case STATUS_SUCCESS: r = 0; break;
    case STATUS_NO_MORE_FILES: r = ERROR_NO_MORE_FILES; break;
    case STATUS_NO_SUCH_FILE: case STATUS_OBJECT_NAME_NOT_FOUND: r = ERROR_FILE_NOT_FOUND; break;
    case STATUS_OBJECT_PATH_NOT_FOUND: r = ERROR_PATH_NOT_FOUND; break;
    case STATUS_ACCESS_DENIED: r = ERROR_ACCESS_DENIED; break;
    case STATUS_INVALID_HANDLE: r = ERROR_INVALID_HANDLE; break;
    case STATUS_INVALID_PARAMETER: r = ERROR_INVALID_PARAMETER; break;
    case STATUS_OBJECT_NAME_COLLISION: r = ERROR_ALREADY_EXISTS; break;
    case STATUS_NOT_A_DIRECTORY: r = ERROR_DIRECTORY; break;
    case STATUS_FILE_IS_A_DIRECTORY: r = ERROR_ACCESS_DENIED; break;
    case STATUS_BUFFER_TOO_SMALL: r = ERROR_INSUFFICIENT_BUFFER; break;
    case STATUS_TOO_MANY_OPENED_FILES: r = ERROR_TOO_MANY_OPEN_FILES; break;
    case STATUS_NOT_IMPLEMENTED: r = ERROR_INVALID_FUNCTION; break;
    default: r = 317; break;   // ERROR_MR_MID_NOT_FOUND, as Windows answers unknown codes
    }
    ret(c, r, 0);
}

// ---- kernel32: misc -------------------------------------------------------------
// DWORD FormatMessageW(DWORD flags, LPCVOID source, DWORD id, DWORD lang, LPWSTR buf, DWORD size, va_list*)
static void s_FormatMessageW(Ctx *c, void *d) {
    (void)d;
    u32 flags = (u32)arg(c, 0), id = (u32)arg(c, 2), size = (u32)arg(c, 5);
    static const struct { u32 id; const char *msg; } known[] = {
        {0, "The operation completed successfully."}, {1, "Incorrect function."},
        {2, "The system cannot find the file specified."}, {3, "The system cannot find the path specified."},
        {4, "The system cannot open the file."}, {5, "Access is denied."}, {6, "The handle is invalid."},
        {8, "Not enough memory resources are available to process this command."},
        {18, "There are no more files."}, {19, "The media is write protected."},
        {32, "The process cannot access the file because it is being used by another process."},
        {50, "The request is not supported."}, {80, "The file exists."}, {87, "The parameter is incorrect."},
        {112, "There is not enough space on the disk."}, {120, "This function is not supported on this system."},
        {122, "The data area passed to a system call is too small."}, {126, "The specified module could not be found."},
        {145, "The directory is not empty."}, {170, "The requested resource is in use."},
        {183, "Cannot create a file when that file already exists."},
        {206, "The filename or extension is too long."}, {267, "The directory name is invalid."},
    };
    const char *msg = NULL;
    char tmp[64];
    for (size_t i = 0; i < sizeof known / sizeof *known; i++) if (known[i].id == id) msg = known[i].msg;
    if (!msg) { snprintf(tmp, sizeof tmp, "Unknown error (0x%x)", id); msg = tmp; }
    size_t n = utf16_of(msg, strlen(msg), NULL, 0);
    u16 *out;
    if (flags & 0x100) {   // FORMAT_MESSAGE_ALLOCATE_BUFFER: LocalAlloc'd, the caller frees with LocalFree
        out = malloc((n + 1) * 2);
        W64(arg(c, 4), (u64)(uintptr_t)out);
    } else {
        if (n + 1 > size) { ret(c, 0, ERROR_INSUFFICIENT_BUFFER); return; }
        out = P(4);
    }
    utf16_of(msg, strlen(msg), out, n);
    out[n] = 0;
    ret(c, n, 0);
}

// int MultiByteToWideChar(UINT codePage, DWORD flags, LPCCH src, int srcLen, LPWSTR dst, int dstLen)
static void s_MultiByteToWideChar(Ctx *c, void *d) {
    (void)d;
    const char *src = P(2);
    int n = (int)(s32)arg(c, 3), cap = (int)(s32)arg(c, 5);
    size_t len = n < 0 ? strlen(src) + 1 : (size_t)n;   // -1: through the NUL
    size_t need = utf16_of(src, len, NULL, 0);
    if (!cap) { ret(c, need, 0); return; }
    if (need > (size_t)cap) { ret(c, 0, ERROR_INSUFFICIENT_BUFFER); return; }
    utf16_of(src, len, P(4), (size_t)cap);
    ret(c, need, 0);
}

// HANDLE GetStdHandle(DWORD) -- STD_INPUT -10, OUTPUT -11, ERROR -12
static void s_GetStdHandle(Ctx *c, void *d) {
    (void)d;
    static u64 std[3];
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    s32 which = (s32)arg(c, 0);
    int fd = which == -10 ? 0 : which == -11 ? 1 : which == -12 ? 2 : -1;
    if (fd < 0) { ret(c, INVALID_HANDLE_VALUE, ERROR_INVALID_PARAMETER); return; }
    pthread_mutex_lock(&lock);
    if (!std[fd]) { Handle h = {.kind = H_STD, .fd = fd}; std[fd] = handle_new(h); }
    u64 v = std[fd];
    pthread_mutex_unlock(&lock);
    ret(c, v, 0);
}

static void s_GetConsoleCP(Ctx *c, void *d) { (void)d; ret(c, 65001, 0); }   // UTF-8

// BOOL SetThreadErrorMode(DWORD newMode, LPDWORD oldMode)
static void s_SetThreadErrorMode(Ctx *c, void *d) {
    (void)d;
    static __thread u32 mode;
    if (arg(c, 1)) W32(arg(c, 1), mode);
    mode = (u32)arg(c, 0);
    ret(c, 1, 0);
}

// HMODULE LoadLibraryExW(...): no Windows libraries here
static void s_LoadLibraryExW(Ctx *c, void *d) { (void)d; ret(c, 0, ERROR_MOD_NOT_FOUND); }
static void s_FreeLibrary(Ctx *c, void *d) { (void)d; ret(c, 1, 0); }
static void s_false_not_supported(Ctx *c, void *d) { (void)d; ret(c, 0, ERROR_NOT_SUPPORTED); }
static void s_false_invalid_handle(Ctx *c, void *d) { (void)d; ret(c, 0, ERROR_INVALID_HANDLE); }
static void s_DeleteVolumeMountPointW(Ctx *c, void *d) { (void)d; ret(c, 0, ERROR_NOT_A_REPARSE_POINT); }
static void s_zero(Ctx *c, void *d) { (void)d; ret(c, 0, 0); }

// ---- time zone ----------------------------------------------------------------
// TIME_ZONE_INFORMATION (172 bytes): Bias @0, StandardName[32] @4, StandardDate @68,
// StandardBias @84, DaylightName[32] @88, DaylightDate @152, DaylightBias @168.
// DYNAMIC_TIME_ZONE_INFORMATION adds TimeZoneKeyName[128] @172 and
// DynamicDaylightTimeDisabled @428 (432 bytes).
// SYSTEMTIME (Windows rule form): wYear 0, wMonth, wDayOfWeek, wDay = week 1-5
// (5 = last), wHour, wMinute...

// the first second of `year` at or after which tm_isdst differs from `from`'s, or -1
static time_t next_transition(time_t from, time_t until) {
    struct tm a; localtime_r(&from, &a);
    time_t lo = from, step = 86400;
    for (time_t t = from + step; t < until; t += step) {
        struct tm b; localtime_r(&t, &b);
        if (b.tm_isdst != a.tm_isdst || b.tm_gmtoff != a.tm_gmtoff) {
            time_t hi = t;
            while (hi - lo > 1) {
                time_t mid = lo + (hi - lo) / 2;
                struct tm m; localtime_r(&mid, &m);
                if (m.tm_isdst == a.tm_isdst && m.tm_gmtoff == a.tm_gmtoff) lo = mid; else hi = mid;
            }
            return hi;
        }
        lo = t;
    }
    return -1;
}

// a transition as a Windows rule, in the local time before it
static void put_rule(u8 *st, time_t t, long gmtoff_before) {
    time_t local = t + gmtoff_before;
    struct tm m; gmtime_r(&local, &m);
    int week = (m.tm_mday - 1) / 7 + 1;
    struct tm next = m; next.tm_mday += 7;
    time_t nt = timegm(&next); struct tm n2; gmtime_r(&nt, &n2);
    if (n2.tm_mon != m.tm_mon) week = 5;   // last such weekday of the month
    memset(st, 0, 16);
    W16(st + 2, m.tm_mon + 1);
    W16(st + 4, m.tm_wday);
    W16(st + 6, week);
    W16(st + 8, m.tm_hour);
    W16(st + 10, m.tm_min);
    W16(st + 12, m.tm_sec);
}

static void put_wstr(u8 *o, size_t cap, const char *s) {
    u16 *w = (u16 *)o;
    size_t n = utf16_of(s, strlen(s), w, cap - 1);
    w[n < cap - 1 ? n : cap - 1] = 0;
}

// fills a TIME_ZONE_INFORMATION for `year` from the C library's zone; returns
// the TIME_ZONE_ID_* now (0 unknown / no DST, 1 standard, 2 daylight)
static u32 fill_tzi(u8 *o, int year) {
    tzset();
    memset(o, 0, 172);
    struct tm jan = {.tm_year = year - 1900, .tm_mon = 0, .tm_mday = 1, .tm_isdst = -1};
    time_t start = timegm(&jan) - 86400, end = start + 368 * 86400;
    time_t t1 = next_transition(start, end), t2 = t1 > 0 ? next_transition(t1, end) : -1;
    struct tm s; localtime_r(&start, &s);
    long std_off = s.tm_gmtoff, dst_off = s.tm_gmtoff;
    if (t1 > 0) {
        struct tm a; localtime_r(&t1, &a);
        if (a.tm_isdst) dst_off = a.tm_gmtoff; else { std_off = a.tm_gmtoff; dst_off = s.tm_gmtoff; }
    }
    W32(o, (u32)(s32)(-std_off / 60));
    put_wstr(o + 4, 32, tzname[0] ? tzname[0] : "");
    put_wstr(o + 88, 32, tzname[1] ? tzname[1] : "");
    if (t1 > 0 && t2 > 0 && dst_off != std_off) {
        struct tm a; localtime_r(&t1, &a);
        time_t to_dst = a.tm_isdst ? t1 : t2, to_std = a.tm_isdst ? t2 : t1;
        put_rule(o + 152, to_dst, std_off);
        put_rule(o + 68, to_std, dst_off);
        W32(o + 168, (u32)(s32)(-(dst_off - std_off) / 60));
        time_t now = time(NULL); struct tm n; localtime_r(&now, &n);
        return n.tm_isdst ? 2 : 1;
    }
    return 0;
}

static int this_year(void) { time_t now = time(NULL); struct tm n; localtime_r(&now, &n); return n.tm_year + 1900; }

// DWORD GetTimeZoneInformation(LPTIME_ZONE_INFORMATION)
static void s_GetTimeZoneInformation(Ctx *c, void *d) { (void)d; ret(c, fill_tzi(P(0), this_year()), 0); }

// DWORD GetDynamicTimeZoneInformation(PDYNAMIC_TIME_ZONE_INFORMATION)
static void s_GetDynamicTimeZoneInformation(Ctx *c, void *d) {
    (void)d;
    u8 *o = P(0);
    u32 r = fill_tzi(o, this_year());
    memset(o + 172, 0, 260);   // no Windows key name: callers fall back to the fields above
    ret(c, r, 0);
}

// BOOL GetTimeZoneInformationForYear(USHORT year, PDYNAMIC_TIME_ZONE_INFORMATION, LPTIME_ZONE_INFORMATION)
static void s_GetTimeZoneInformationForYear(Ctx *c, void *d) {
    (void)d;
    fill_tzi(P(2), (int)(u16)arg(c, 0));
    ret(c, 1, 0);
}

// DWORD EnumDynamicTimeZoneInformation(DWORD index, PDYNAMIC_TIME_ZONE_INFORMATION): no registry zones
static void s_EnumDynamicTimeZoneInformation(Ctx *c, void *d) { (void)d; ret(c, ERROR_NO_MORE_ITEMS, 0); }
// DWORD GetDynamicTimeZoneInformationEffectiveYears(...)
static void s_GetDynamicTimeZoneInformationEffectiveYears(Ctx *c, void *d) { (void)d; ret(c, ERROR_FILE_NOT_FOUND, 0); }

// ---- advapi32: the registry is empty -------------------------------------------
static void s_RegOpenKeyExW(Ctx *c, void *d) { (void)d; ret(c, ERROR_FILE_NOT_FOUND, 0); }   // LSTATUS
static void s_RegCloseKey(Ctx *c, void *d) { (void)d; ret(c, ERROR_SUCCESS, 0); }
static void s_RegNoKey(Ctx *c, void *d) { (void)d; ret(c, ERROR_INVALID_HANDLE, 0); }

// ---- iphlpapi -----------------------------------------------------------------
static void s_GetNetworkParams(Ctx *c, void *d) { (void)d; ret(c, ERROR_NOT_SUPPORTED, 0); }   // DWORD

// ---- table --------------------------------------------------------------------
typedef struct { const char *module, *entry; rc_stub_fn fn; } Shim;
static const Shim g_shims[] = {
    {"bcrypt", "BCryptGenRandom", s_BCryptGenRandom},
    {"kernel32", "GetFileAttributesExW", s_GetFileAttributesExW},
    {"kernel32", "GetFileAttributesW", s_GetFileAttributesW},
    {"kernel32", "CreateDirectoryW", s_CreateDirectoryW},
    {"kernel32", "RemoveDirectoryW", s_RemoveDirectoryW},
    {"kernel32", "DeleteFileW", s_DeleteFileW},
    {"kernel32", "CreateFileW", s_CreateFileW},
    {"kernel32", "CloseHandle", s_CloseHandle},
    {"kernel32", "GetFileInformationByHandleEx", s_GetFileInformationByHandleEx},
    {"kernel32", "GetFullPathNameW", s_GetFullPathNameW},
    {"kernel32", "FindFirstFileExW", s_FindFirstFileExW},
    {"kernel32", "FindNextFileW", s_FindNextFileW},
    {"kernel32", "FindClose", s_FindClose},
    {"kernel32", "FormatMessageW", s_FormatMessageW},
    {"kernel32", "MultiByteToWideChar", s_MultiByteToWideChar},
    {"kernel32", "GetStdHandle", s_GetStdHandle},
    {"kernel32", "GetConsoleCP", s_GetConsoleCP},
    {"kernel32", "GetConsoleOutputCP", s_GetConsoleCP},
    {"kernel32", "GetConsoleScreenBufferInfo", s_false_invalid_handle},
    {"kernel32", "ReadConsoleInputW", s_false_invalid_handle},
    {"kernel32", "SetThreadErrorMode", s_SetThreadErrorMode},
    {"kernel32", "LoadLibraryExW", s_LoadLibraryExW},
    {"kernel32", "FreeLibrary", s_FreeLibrary},
    {"kernel32", "GetFileMUIPath", s_false_not_supported},
    {"kernel32", "DeleteVolumeMountPointW", s_DeleteVolumeMountPointW},
    {"kernel32", "GetTimeZoneInformation", s_GetTimeZoneInformation},
    {"kernel32", "GetDynamicTimeZoneInformation", s_GetDynamicTimeZoneInformation},
    {"kernel32", "GetTimeZoneInformationForYear", s_GetTimeZoneInformationForYear},
    {"kernel32", "EnumDynamicTimeZoneInformation", s_EnumDynamicTimeZoneInformation},
    {"kernel32", "GetDynamicTimeZoneInformationEffectiveYears", s_GetDynamicTimeZoneInformationEffectiveYears},
    {"ntdll", "NtCreateFile", s_NtCreateFile},
    {"ntdll", "NtQueryDirectoryFile", s_NtQueryDirectoryFile},
    {"ntdll", "NtClose", s_NtClose},
    {"ntdll", "RtlNtStatusToDosError", s_RtlNtStatusToDosError},
    {"advapi32", "RegOpenKeyExW", s_RegOpenKeyExW},
    {"advapi32", "RegCloseKey", s_RegCloseKey},
    {"advapi32", "RegEnumKeyExW", s_RegNoKey},
    {"advapi32", "RegQueryInfoKeyW", s_RegNoKey},
    {"advapi32", "RegQueryValueExW", s_RegNoKey},
    {"user32", "LoadStringW", s_zero},
    {"iphlpapi", "GetNetworkParams", s_GetNetworkParams},
};

// "KERNEL32.dll" -> "kernel32"; the API sets (api-ms-win-core-*) are kernel32's
static void module_key(const char *module, char *out, size_t cap) {
    size_t n = 0;
    for (const char *p = module; *p && n + 1 < cap; p++) out[n++] = (char)((*p >= 'A' && *p <= 'Z') ? *p + 32 : *p);
    out[n] = 0;
    if (n > 4 && !strcmp(out + n - 4, ".dll")) out[n - 4] = 0;
    if (!strncmp(out, "api-ms-win-", 11) || !strcmp(out, "kernelbase")) strcpy(out, "kernel32");
}

static int is_system_module(const char *key) {
    static const char *sys[] = {"kernel32", "ntdll", "bcrypt", "advapi32", "user32", "iphlpapi", "ole32", "oleaut32",
                                "shell32", "shlwapi", "ws2_32", "secur32", "crypt32", "ncrypt", "version", "psapi",
                                "dbghelp", "winmm", "gdi32", "comctl32", "uxtheme", "dwmapi", "sspicli"};
    for (size_t i = 0; i < sizeof sys / sizeof *sys; i++) if (!strcmp(key, sys[i])) return 1;
    return 0;
}

static int g_verbose = -1;
static int verbose(void) { if (g_verbose < 0) g_verbose = getenv("RC_VERBOSE") != NULL; return g_verbose; }

static const char *intern_name(const char *key, const char *entry) {
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    static char *names[256];
    static int count;
    char buf[192];
    snprintf(buf, sizeof buf, "%s!%s", key, entry);
    pthread_mutex_lock(&lock);
    for (int i = 0; i < count; i++)
        if (!strcmp(names[i], buf)) { pthread_mutex_unlock(&lock); return names[i]; }
    char *n = strdup(buf);
    if (count < 256) names[count++] = n;
    pthread_mutex_unlock(&lock);
    return n;
}

static void s_missing(Ctx *c, void *name) {
    if (verbose()) fprintf(stderr, "recomp: P/Invoke %s has no shim: failing with ERROR_CALL_NOT_IMPLEMENTED\n", (const char *)name);
    ret(c, 0, ERROR_CALL_NOT_IMPLEMENTED);
}

rc_stub_fn rc_pinvoke_shim(const char *module, const char *entry) {
    char key[64];
    module_key(module, key, sizeof key);
    size_t n = strlen(entry);
    for (size_t i = 0; i < sizeof g_shims / sizeof *g_shims; i++) {
        const Shim *s = &g_shims[i];
        if (strcmp(s->module, key)) continue;
        // exact, or the W form of a name declared without it (CharSet.Unicode, ExactSpelling = false)
        if (!strcmp(s->entry, entry) || (!strncmp(s->entry, entry, n) && !strcmp(s->entry + n, "W"))) return s->fn;
    }
    return NULL;
}

// A guest-callable stub for a Windows system function, or 0 when `module` is
// not a Windows system library (the native resolver takes it then).
u64 rc_pinvoke_system(const char *module, const char *entry) {
    char key[64];
    module_key(module, key, sizeof key);
    if (!is_system_module(key)) return 0;
    rc_stub_fn fn = rc_pinvoke_shim(module, entry);
    if (verbose()) fprintf(stderr, "recomp: P/Invoke %s!%s -> %s\n", key, entry, fn ? "shim" : "not implemented");
    if (fn) return rc_host_stub(fn, NULL);
    return rc_host_stub(s_missing, (void *)intern_name(key, entry));   // one stub per name
}

// ---- plugins with a Mac build ---------------------------------------------------
typedef void (*rc_pinvoke_thunk)(Ctx *c, void *fn);
typedef struct { const char *name; rc_pinvoke_thunk thunk; } rc_pinvoke_row;
// from rc_pinvokes.c (recomp/pinvokes.py); absent in tests that do not link it
extern const unsigned rc_pinvoke_count __attribute__((weak));
extern const rc_pinvoke_row rc_pinvoke_table[] __attribute__((weak));

static rc_pinvoke_thunk pinvoke_thunk(const char *entry) {
    if (!&rc_pinvoke_count || !rc_pinvoke_table) return NULL;
    unsigned lo = 0, hi = rc_pinvoke_count;
    while (lo < hi) {
        unsigned mid = (lo + hi) / 2;
        int d = strcmp(rc_pinvoke_table[mid].name, entry);
        if (d == 0) return rc_pinvoke_table[mid].thunk;
        if (d < 0) lo = mid + 1; else hi = mid;
    }
    return NULL;
}

// the folder plugins are looked up in: $RC_PLUGIN_DIR, else this library's
static void plugin_dir_init(char *dir, size_t cap) {
    const char *e = getenv("RC_PLUGIN_DIR");
    if (e) { snprintf(dir, cap, "%s", e); return; }
    Dl_info di;
    if (dladdr((const void *)&plugin_dir_init, &di) && di.dli_fname) {
        snprintf(dir, cap, "%s", di.dli_fname);
        char *slash = strrchr(dir, '/');
        if (slash) *slash = 0;
    }
}

static void *plugin_open(const char *key) {
    static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
    static struct { char key[64]; void *h; } libs[16];
    static int n;
    pthread_mutex_lock(&lock);
    for (int i = 0; i < n; i++)
        if (!strcmp(libs[i].key, key)) { pthread_mutex_unlock(&lock); return libs[i].h; }
    char path[4200];
    char dir[4096] = "";
    plugin_dir_init(dir, sizeof dir);
    snprintf(path, sizeof path, "%s/lib%s.dylib", dir, key);
    void *h = access(path, F_OK) == 0 ? dlopen(path, RTLD_NOW | RTLD_LOCAL) : NULL;
    if (verbose()) fprintf(stderr, "recomp: plugin %s: %s%s%s\n", key, h ? path : "not found at ", h ? "" : path,
                           h || access(path, F_OK) ? "" : dlerror());
    if (n < 16) { snprintf(libs[n].key, sizeof libs[n].key, "%s", key); libs[n].h = h; n++; }
    pthread_mutex_unlock(&lock);
    return h;
}

// FMOD's System::loadPlugin with a plugin the game names by its Windows file
// (FMOD for Unity builds <app>/Contents/Plugins/<name>.dylib from the plugin
// list in its settings). A Mac build of it beside the game library
// (<name>.dylib or lib<name>.dylib) is loaded instead. Without one, the plugin
// is skipped with a warning and FMOD_OK, because FMOD for Unity treats a failed
// plugin load as fatal: FMOD then starts, and only an event that uses the
// plugin fails (FMOD_ERR_PLUGIN_MISSING when it loads).
typedef int32_t (*fmod_load_plugin_fn)(void *system, const char *file, uint32_t *handle, uint32_t priority);
static void s_fmod_load_plugin(Ctx *c, void *fn) {
    void *system = (void *)(uintptr_t)arg(c, 0);
    const char *file = (const char *)(uintptr_t)arg(c, 1);
    uint32_t *handle = (uint32_t *)(uintptr_t)arg(c, 2);
    uint32_t priority = (uint32_t)arg(c, 3);
    fmod_load_plugin_fn load = (fmod_load_plugin_fn)fn;
    if (!file || access(file, F_OK) == 0) { c->r[0] = (u64)(uint32_t)load(system, file, handle, priority); return; }
    char name[256], dir[4096] = "", path[4500];
    const char *base = strrchr(file, '/');
    snprintf(name, sizeof name, "%s", base ? base + 1 : file);
    char *dot = strrchr(name, '.');
    if (dot) *dot = 0;
    plugin_dir_init(dir, sizeof dir);
    static const char *const forms[] = {"%s/%s.dylib", "%s/lib%s.dylib"};
    for (int i = 0; i < 2; i++) {
        snprintf(path, sizeof path, forms[i], dir, name);
        if (access(path, F_OK) == 0) {
            int32_t r = load(system, path, handle, priority);
            if (verbose() || r) fprintf(stderr, "recomp: FMOD plugin %s: %s (result %d)\n", name, path, r);
            c->r[0] = (u64)(uint32_t)r;
            return;
        }
    }
    fprintf(stderr, "recomp: warning: FMOD plugin %s has no Mac build (%s); skipped, events that use it will not play\n",
            name, file);
    if (handle) *handle = 0;
    c->r[0] = 0;   // FMOD_OK
}

// FMOD calls that take callbacks inside a structure. A delegate passed as an
// argument becomes a host trampoline in the generated thunk, but one in a
// field (FMOD for Unity's DSP_DESCRIPTION.read, which the game's lip sync uses
// to capture a voice) reaches FMOD as the reverse P/Invoke wrapper's address in
// the Windows image, and FMOD's mixer thread then jumps into x86-64 code. So
// the structure is copied with those fields swapped for trampolines. The
// layouts are FMOD's C ones (fmod_dsp.h, fmod.h, fmod_studio_common.h),
// identical for Windows x64 and macOS arm64: ints and pointers only. A copy is
// made only when a field points into the game, and kept: FMOD may hold on to it
// (a DSP description, a nonblocking sound's callbacks). Identical copies are
// shared (the lip sync creates the same DSP for every line).
typedef struct {
    const char *entry;
    int arg;                       // which argument points at the structure
    unsigned size;
    unsigned short fields[12];     // offsets of callback fields, 0-terminated
    unsigned short float_field;    // a callback with a float argument (no trampoline fits), or 0
} FmodCallbackStruct;
static const FmodCallbackStruct fmod_callback_structs[] = {
    // FMOD_DSP_DESCRIPTION: create release reset read process setposition, the
    // parameter get/set callbacks, shouldiprocess, sys_register/deregister/mix
    {"FMOD5_System_CreateDSP", 1, 216, {48, 56, 64, 72, 80, 88, 120, 128, 136, 144, 152, 160}, 112},
    {"FMOD5_System_RegisterDSP", 1, 216, {48, 56, 64, 72, 80, 88, 120, 128, 136, 144, 152, 160}, 112},
    // FMOD_CREATESOUNDEXINFO: pcmread pcmsetpos nonblock, user file callbacks
    {"FMOD5_System_CreateSound", 3, 224, {56, 64, 72, 120, 128, 136, 144, 152, 160}, 0},
    {"FMOD5_System_CreateStream", 3, 224, {56, 64, 72, 120, 128, 136, 144, 152, 160}, 0},
    // FMOD_STUDIO_BANK_INFO: open close read seek
    {"FMOD_Studio_System_LoadBankCustom", 1, 56, {24, 32, 40, 48}, 0},
};
// the DSP description's callbacks after offset 160 (DSP only)
static const unsigned short fmod_dsp_more[] = {168, 176, 192, 200, 208, 0};

typedef struct { const FmodCallbackStruct *s; rc_pinvoke_thunk thunk; void *fn; } FmodCallbackCall;

static int fmod_fix_field(u8 *copy, unsigned off) {
    u64 v;
    memcpy(&v, copy + off, 8);
    if (!v || !rc_is_guest_code(v)) return 0;
    v = rc_tramp_for(v);
    memcpy(copy + off, &v, 8);
    return 1;
}

static void s_fmod_callback_struct(Ctx *c, void *data) {
    const FmodCallbackCall *k = data;
    static const int reg[4] = {1, 2, 8, 9};
    u8 *p = (u8 *)(uintptr_t)arg(c, k->s->arg);
    int guest = 0;
    if (p) {
        for (int i = 0; i < 12 && k->s->fields[i]; i++) {
            u64 v; memcpy(&v, p + k->s->fields[i], 8);
            guest |= v && rc_is_guest_code(v);
        }
        if (k->s->size == 216)
            for (int i = 0; fmod_dsp_more[i]; i++) {
                u64 v; memcpy(&v, p + fmod_dsp_more[i], 8);
                guest |= v && rc_is_guest_code(v);
            }
    }
    if (guest) {
        u8 *copy = malloc(k->s->size);
        memcpy(copy, p, k->s->size);
        // the same structure as before: hand out the earlier copy
        static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
        static struct { const u8 *orig; unsigned size; u8 *fixed; } seen[64];
        static int nseen;
        pthread_mutex_lock(&lock);
        for (int i = 0; i < nseen; i++)
            if (seen[i].size == k->s->size && !memcmp(seen[i].orig, copy, k->s->size)) {
                free(copy);
                copy = seen[i].fixed;
                pthread_mutex_unlock(&lock);
                goto pass;
            }
        pthread_mutex_unlock(&lock);
        int n = 0;
        for (int i = 0; i < 12 && k->s->fields[i]; i++) n += fmod_fix_field(copy, k->s->fields[i]);
        if (k->s->size == 216)
            for (int i = 0; fmod_dsp_more[i]; i++) n += fmod_fix_field(copy, fmod_dsp_more[i]);
        if (k->s->float_field) {
            u64 v; memcpy(&v, copy + k->s->float_field, 8);
            if (v && rc_is_guest_code(v)) {
                fprintf(stderr, "recomp: warning: %s: a callback with a float argument (offset %u) is not bridged; "
                        "left out\n", k->s->entry, k->s->float_field);
                v = 0; memcpy(copy + k->s->float_field, &v, 8);
            }
        }
        if (verbose()) fprintf(stderr, "recomp: %s: %d callbacks in the structure bridged\n", k->s->entry, n);
        pthread_mutex_lock(&lock);
        if (nseen < 64) {
            u8 *orig = malloc(k->s->size);
            memcpy(orig, p, k->s->size);
            seen[nseen].orig = orig; seen[nseen].size = k->s->size; seen[nseen].fixed = copy; nseen++;
        }
        pthread_mutex_unlock(&lock);
    pass:
        // the thunk reads the argument where the guest put it
        if (k->s->arg < 4) c->r[reg[k->s->arg]] = (u64)(uintptr_t)copy;
        else W64(c->r[4] + 8 + 8 * (u64)k->s->arg, (u64)(uintptr_t)copy);
    }
    k->thunk(c, k->fn);
}

// A guest-callable stub for a plugin function from its Mac build, or 0 (no
// such library or entry point, or no thunk): the native resolver takes it then.
u64 rc_pinvoke_plugin(const char *module, const char *entry) {
    char key[64];
    module_key(module, key, sizeof key);
    if (is_system_module(key)) return 0;
    void *h = plugin_open(key);
    if (!h) return 0;
    void *fn = dlsym(h, entry);
    rc_pinvoke_thunk t = fn ? pinvoke_thunk(entry) : NULL;
    if (fn && !strcmp(entry, "FMOD5_System_LoadPlugin")) t = s_fmod_load_plugin;
    for (size_t i = 0; t && i < sizeof fmod_callback_structs / sizeof *fmod_callback_structs; i++)
        if (!strcmp(entry, fmod_callback_structs[i].entry)) {
            FmodCallbackCall *k = malloc(sizeof *k);
            *k = (FmodCallbackCall){&fmod_callback_structs[i], t, fn};
            return rc_host_stub(s_fmod_callback_struct, k);
        }
    if (verbose() && !t)
        fprintf(stderr, "recomp: plugin %s!%s: %s\n", key, entry, fn ? "no thunk (recomp/pinvokes.py)" : "no such entry point");
    return t ? rc_host_stub(t, fn) : 0;
}
