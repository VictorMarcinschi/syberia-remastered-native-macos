// Behavior probe for the C runtime's math functions in the user's
// GameAssembly.dll (used by recomp/crt_bind.py).
//
// The Windows CRT functions have no names and their call graphs don't tell
// sin from cos, but what they compute does. For every candidate address this
// runs the translated function on fixed inputs, each in a forked child (a
// candidate that is not a math function may crash or hang), and prints what it
// returned. It prints native libm's results for the same inputs too, so the
// matching in Python compares like with like.
//
//   crt_probe <GameAssembly.dll> < rvas.txt > results.jsonl
//
// Output rows:
//   {"ref":"sin","mode":"d","out":[...]}            native libm
//   {"rva":"0x3f9918","mode":"d","out":[...]}       translated candidate
// Each value is the result's bit pattern in hex, or null where the run failed.
#include <fcntl.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

#include "rc_runtime.h"

// first argument; second argument (binary functions, ldexp's exponent).
// Safe values first; out-of-domain and special ones last. (No nextafter among
// the references: it is within an ulp of identity, which any function that
// leaves xmm0 alone would match.)
static const double IN1[] = {0.3, 0.7, 0.1, 0.55, 0.9, 1.5, 2.25, 3.7, 10.5, 0.01, 100.0, -0.4,
                             -2.5, 2.5, -0.5, 0.5, -1.75, 1e-5, 7.0, -3.3};
static const double IN2[] = {1.7, 0.45, 2.0, -3.1, 0.6, 1.3, -2.5, 0.8, 1.9, 4.0, -0.5, 2.2,
                             1.6, 3.0, -2.4, 0.7, 1.1, 5.0, -0.35, 2.9};
#define N_IN ((int)(sizeof IN1 / sizeof IN1[0]))
static const int IEXP[] = {3, -2, 5, 1, 0, 7, -4, 2, 10, -1, 4, 6, -3, 8, 2, 1, 3, -5, 9, 0};

typedef struct { const char *name; char mode; int kind; void *fn; } Ref;
// kind: 1 unary, 2 binary, 3 (x, int), 4 modf-like (x, ptr): result and stored part
#define U(F) {#F, 'd', 1, (void *)(double (*)(double))F}, {#F "f", 'f', 1, (void *)(float (*)(float))F##f}
#define B(F) {#F, 'd', 2, (void *)(double (*)(double, double))F}, {#F "f", 'f', 2, (void *)(float (*)(float, float))F##f}
static const Ref REFS[] = {
    U(sin), U(cos), U(tan), U(asin), U(acos), U(atan), U(sinh), U(cosh), U(tanh), U(asinh), U(acosh), U(atanh),
    U(exp), U(exp2), U(expm1), U(log), U(log10), U(log2), U(log1p), U(sqrt), U(cbrt), U(ceil), U(floor),
    U(trunc), U(round), U(rint), U(fabs), U(erf), U(erfc), U(tgamma), U(lgamma), U(logb),
    B(pow), B(atan2), B(fmod), B(hypot), B(remainder), B(fmin), B(fmax), B(copysign), B(fdim),
    {"ldexp", 'd', 3, (void *)ldexp}, {"ldexpf", 'f', 3, (void *)ldexpf},
    {"modf", 'd', 4, (void *)modf}, {"modff", 'f', 4, (void *)modff},
};

static uint64_t dbits(double v) { uint64_t u; memcpy(&u, &v, 8); return u; }
static uint64_t fbits(float v) { uint32_t u; memcpy(&u, &v, 4); return u; }

static void ref_row(const Ref *r) {
    printf("{\"ref\":\"%s\",\"mode\":\"%c\",\"kind\":%d,\"out\":[", r->name, r->mode, r->kind);
    for (int i = 0; i < N_IN; i++) {
        uint64_t v, part = 0;
        if (r->mode == 'd') {
            double x = IN1[i], y = IN2[i], ip = 0;
            switch (r->kind) {
            case 1: v = dbits(((double (*)(double))r->fn)(x)); break;
            case 2: v = dbits(((double (*)(double, double))r->fn)(x, y)); break;
            case 3: v = dbits(((double (*)(double, int))r->fn)(x, IEXP[i])); break;
            default: v = dbits(((double (*)(double, double *))r->fn)(x, &ip)); part = dbits(ip);
            }
        } else {
            float x = (float)IN1[i], y = (float)IN2[i], ip = 0;
            switch (r->kind) {
            case 1: v = fbits(((float (*)(float))r->fn)(x)); break;
            case 2: v = fbits(((float (*)(float, float))r->fn)(x, y)); break;
            case 3: v = fbits(((float (*)(float, int))r->fn)(x, IEXP[i])); break;
            default: v = fbits(((float (*)(float, float *))r->fn)(x, &ip)); part = fbits(ip);
            }
        }
        if (r->kind == 4) printf("%s\"%llx:%llx\"", i ? "," : "", (unsigned long long)v, (unsigned long long)part);
        else printf("%s\"%llx\"", i ? "," : "", (unsigned long long)v);
    }
    printf("]}\n");
}

// One translated call in a child process. Writes "result:stored" to the pipe.
static int run_one(uint64_t rva, char mode, int i, uint64_t *out, uint64_t *part) {
    int fds[2];
    if (pipe(fds)) return 0;
    fflush(stdout);
    pid_t pid = fork();
    if (pid == 0) {
        close(fds[0]);
        // a child that unwinds out of the call instead of returning must not
        // read the parent's input or print rows
        int devnull = open("/dev/null", O_RDWR);
        dup2(devnull, 0); dup2(devnull, 1);
        ualarm(300000, 0);
        static uint64_t scratch[8];   // the out-parameter of modf-like functions
        memset(scratch, 0, sizeof scratch);
        u64 ia[4] = {0, 0, 0, 0};
        X128 xa[4];
        memset(xa, 0, sizeof xa);
        if (mode == 'd') { xa[0].q[0] = dbits(IN1[i]); xa[1].q[0] = dbits(IN2[i]); }
        else { xa[0].q[0] = fbits((float)IN1[i]); xa[1].q[0] = fbits((float)IN2[i]); }
        // second integer position: the exponent for ldexp, else the out-pointer
        ia[1] = (u64)IEXP[i];
        X128 xr;
        // ldexp-like reads edx; modf-like writes through rdx. Run both shapes:
        // first with an exponent, then with a pointer.
        rc_invoke(rva, ia, xa, &xr);
        uint64_t r1 = mode == 'd' ? xr.q[0] : (xr.q[0] & 0xffffffffu);
        ia[1] = (u64)(uintptr_t)scratch;
        rc_invoke(rva, ia, xa, &xr);
        uint64_t r2 = mode == 'd' ? xr.q[0] : (xr.q[0] & 0xffffffffu);
        uint64_t st = mode == 'd' ? scratch[0] : (scratch[0] & 0xffffffffu);
        uint64_t msg[3] = {r1, r2, st};
        ssize_t w = write(fds[1], msg, sizeof msg);
        _exit(w == sizeof msg ? 0 : 1);
    }
    close(fds[1]);
    uint64_t msg[3];
    ssize_t n = read(fds[0], msg, sizeof msg);
    close(fds[0]);
    int status = 0;
    waitpid(pid, &status, 0);
    if (n != sizeof msg || !WIFEXITED(status) || WEXITSTATUS(status)) return 0;
    out[0] = msg[0]; out[1] = msg[1]; *part = msg[2];
    return 1;
}

int main(int argc, char **argv) {
    if (argc != 2) { fprintf(stderr, "usage: crt_probe <GameAssembly.dll> < rvas.txt\n"); return 2; }
    setenv("RC_ABORT", "1", 1);
    if (rc_load_image(argv[1]) < 0) { fprintf(stderr, "crt_probe: cannot load %s\n", argv[1]); return 1; }
    signal(SIGPIPE, SIG_IGN);
    for (size_t k = 0; k < sizeof REFS / sizeof REFS[0]; k++) ref_row(&REFS[k]);
    char line[64];
    pid_t parent = getpid();
    while (getpid() == parent && fgets(line, sizeof line, stdin)) {
        uint64_t rva = strtoull(line, NULL, 0);
        if (!rva || !rc_lookup(rva)) continue;
        for (int m = 0; m < 2; m++) {
            char mode = m ? 'f' : 'd';
            // out: result with an exponent in edx | result with a pointer in rdx : stored part
            printf("{\"rva\":\"%#llx\",\"mode\":\"%c\",\"out\":[", (unsigned long long)rva, mode);
            for (int i = 0; i < N_IN; i++) {
                uint64_t o[2], part;
                if (run_one(rva, mode, i, o, &part))
                    printf("%s\"%llx|%llx:%llx\"", i ? "," : "", (unsigned long long)o[0], (unsigned long long)o[1],
                           (unsigned long long)part);
                else
                    printf("%snull", i ? "," : "");
            }
            printf("]}\n");
            fflush(stdout);
        }
    }
    if (getpid() != parent) _exit(1);
    return 0;
}
