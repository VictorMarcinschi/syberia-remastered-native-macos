// Which screen resolutions the game accepts, and the one to offer when the
// display has none (rc_il2cpp.cpp, Screen.resolutions).
#pragma once
#include <cstdint>

// The aspect ratios GameSettings.ScanResolutions keeps (reduced): 16:10, 16:9
// and the ones it files under 21:9. It drops every other resolution.
static inline bool rc_resolution_accepted(int32_t w, int32_t h) {
    if (w <= 0 || h <= 0) return false;
    int32_t a = w, b = h;
    while (b) { int32_t t = a % b; a = b; b = t; }
    w /= a; h /= a;
    static const int32_t ok[][2] = {{8, 5}, {16, 9}, {7, 3}, {64, 27}, {43, 18}, {12, 5}};
    for (auto &r : ok) if (w == r[0] && h == r[1]) return true;
    return false;
}

// The largest 16:10 resolution inside w x h (1728x1117 -> 1728x1080).
static inline bool rc_resolution_fit(int32_t w, int32_t h, int32_t *fw, int32_t *fh) {
    int32_t k = w / 8 < h / 5 ? w / 8 : h / 5;
    if (k <= 0) return false;
    *fw = 8 * k; *fh = 5 * k;
    return true;
}
