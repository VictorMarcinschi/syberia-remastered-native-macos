// A stand-in native plugin for the P/Invoke bridge test (recomp/tests/pinvoke_test.c):
// the argument shapes FMOD's C API uses. Built as libtplug.dylib. Our code.
#include <stdint.h>

typedef struct { uint32_t a, b; } PID;   // like FMOD_STUDIO_PARAMETER_ID, 8 bytes by value

int32_t tp_scale(int64_t handle, float v, int32_t *out) { *out = (int32_t)(v * 100.0f) + (int32_t)handle; return 0; }
int32_t tp_pid(int64_t handle, PID id, uint32_t *out) { out[0] = id.a; out[1] = id.b; return (int32_t)handle; }
int32_t tp_many(int32_t a, int32_t b, int32_t c, int32_t d, float e, int32_t f, double g, int64_t h) {
    return a + 2 * b + 3 * c + 4 * d + (int32_t)(e * 5.0f) + 6 * f + (int32_t)(g * 7.0) + (int32_t)(8 * h);
}
int32_t tp_callback(int32_t (*cb)(uint32_t type, int64_t ev, int64_t params), uint32_t type) {
    return cb(type, 0x1234, 0x5678) + 1;
}
float tp_ret_float(float a, double b) { return a + (float)b; }

// like FMOD_System_LoadPlugin: 23 (FMOD_ERR_FILE_NOTFOUND) unless the file exists
#include <unistd.h>
#include <string.h>
static char tp_loaded[1024];
int32_t FMOD5_System_LoadPlugin(void *system, const char *file, uint32_t *handle, uint32_t priority) {
    (void)system; (void)priority;
    if (access(file, F_OK)) return 23;
    strncpy(tp_loaded, file, sizeof tp_loaded - 1);
    *handle = 77;
    return 0;
}
const char *tp_last_loaded(void) { return tp_loaded; }
