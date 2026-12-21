// C++ exception test cases. Compiled twice: as a Windows x64 DLL (MSVC EH
// tables, catch/cleanup funclets; translated) and natively for arm64 (the
// expected results). Our own code; no game material. No CRT.
#include <stdint.h>

typedef int64_t i64;

#ifdef _WIN32
#define EXPORT extern "C" __declspec(dllexport)
#define IMPORT extern "C" __declspec(dllimport)
#else
#define EXPORT extern "C" __attribute__((visibility("default")))
#define IMPORT extern "C"
#endif
#define NOINLINE __attribute__((noinline))

// Same shape as libil2cpp's managed-exception carrier.
struct Il2CppExceptionWrapper {
    void *ex;
    Il2CppExceptionWrapper(void *e) : ex(e) {}
};
IMPORT void host_raise(void *ex);   // the host throws Il2CppExceptionWrapper(ex)

static volatile i64 g_dtors, g_seen;

struct Guard {
    i64 v;
    NOINLINE Guard(i64 x) : v(x) { g_seen = g_seen + 1; }
    NOINLINE ~Guard() { g_dtors = g_dtors + v; }
};
struct Base { i64 x; };
struct Derived : Base { i64 y; };

NOINLINE static void thrower(i64 a) {
    switch (a & 7) {
    case 1: throw (int)(a * 3);
    case 2: throw (i64)a;
    case 3: { Derived d; d.x = a + 11; d.y = a; throw d; }
    case 4: throw Il2CppExceptionWrapper((void *)(a ^ 0x5a5a));
    case 5: host_raise((void *)(a + 0x77));
    default: break;
    }
}

EXPORT i64 t_eh_basic(i64 a, i64 b) {
    try {
        thrower(a);
        return b;
    } catch (int e) {
        return e + 1000;
    } catch (i64 e) {
        return e * 7;
    } catch (Base &e) {
        return e.x + 5;
    } catch (Il2CppExceptionWrapper &w) {
        return (i64)w.ex * 3;
    }
}

NOINLINE static i64 mid(i64 a) {
    Guard g1(1);
    {
        Guard g2(10);
        thrower(a);
    }
    Guard g3(100);
    thrower(a >> 3);
    return a;
}

EXPORT i64 t_eh_cleanup(i64 a, i64 b) {
    g_dtors = 0;
    i64 r;
    try {
        r = mid(a) & 0xffff;
    } catch (...) {
        r = -1;
    }
    return r * 10000 + g_dtors + b * 0;
}

EXPORT i64 t_eh_rethrow(i64 a, i64 b) {
    i64 g = 0;
    try {
        try {
            Guard k(1000);
            thrower(a);
        } catch (int e) {
            g = e + b;
            throw;
        }
    } catch (int e) {
        return e + g + g_dtors;
    } catch (...) {
        return 2;
    }
    return 3;
}

EXPORT i64 t_eh_nested_in_catch(i64 a, i64 b) {
    try {
        thrower(a);
    } catch (...) {
        try {
            thrower(b | 1);
        } catch (int e) {
            return e;
        }
    }
    return 0;
}

EXPORT i64 t_eh_throw_from_catch(i64 a, i64 b) {
    try {
        try {
            thrower(a);
        } catch (i64 e) {
            throw (int)(e + 1);
        }
    } catch (int e) {
        return e * 2 + b;
    } catch (...) {
        return -5;
    }
    return 9;
}

EXPORT i64 t_eh_wrapper(i64 a, i64 b) {
    try {
        if (a & 1) host_raise((void *)b);
        if (a & 2) throw Il2CppExceptionWrapper((void *)(b + 1));
        return 0;
    } catch (Il2CppExceptionWrapper &w) {
        return (i64)w.ex;
    }
}

EXPORT i64 t_eh_loop(i64 a, i64 b) {
    i64 s = 0;
    for (i64 i = 0; i < (a & 15); i++) {
        try {
            Guard g(i);
            thrower(i + b);
            s += 1000;
        } catch (int e) {
            s += e;
        } catch (...) {
            s += 1;
        }
    }
    return s + g_dtors;
}

// Not caught in the guest: the host catches it (tests unwinding out of rc_invoke).
EXPORT i64 t_eh_escape(i64 a, i64 b) {
    Guard g(5);
    thrower(a);
    return b;
}
