// Which screen resolutions the game accepts, the one to add to the display's
// and the one to start at (rc_il2cpp.cpp, Screen.resolutions).
#pragma once
#include <cstddef>
#include <cstdint>

struct RcResolution { int32_t width, height; uint32_t rate_num, rate_den; };   // UnityEngine.Resolution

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

// The resolution to add to Unity's list and its place there (the list goes up
// by width, then height). Unity's Mac player ends the modes of the display with
// the screen's size in points, without a refresh rate, when no mode has it. If
// the game would drop that one, it gets the 16:10 resolution inside it, with
// the rate of the largest mode (the game's menu shows it). If there is no such
// entry, the largest one is used, and only when the game would accept nothing.
static inline bool rc_resolution_to_add(const RcResolution *in, size_t n, RcResolution *add, size_t *at) {
    const RcResolution *points = nullptr, *largest = nullptr;
    bool any = false;
    for (size_t i = 0; i < n; i++) {
        bool ok = rc_resolution_accepted(in[i].width, in[i].height);
        any |= ok;
        if (!in[i].rate_num && !ok) points = &in[i];
        if (!largest || (int64_t)in[i].width * in[i].height > (int64_t)largest->width * largest->height) largest = &in[i];
    }
    const RcResolution *from = points ? points : any ? nullptr : largest;
    if (!from) return false;
    *add = *largest;
    if (!rc_resolution_fit(from->width, from->height, &add->width, &add->height)) return false;
    *at = n;
    for (size_t i = n; i-- > 0;) {
        if (in[i].width == add->width && in[i].height == add->height) return false;
        if (in[i].width > add->width || (in[i].width == add->width && in[i].height > add->height)) *at = i;
    }
    return true;
}

// The resolution to start at on a screen of w x h points: that, or the 16:10
// one inside it when the game would drop it.
static inline bool rc_resolution_start(int32_t w, int32_t h, int32_t *sw, int32_t *sh) {
    if (!rc_resolution_accepted(w, h)) return rc_resolution_fit(w, h, sw, sh);
    *sw = w; *sh = h;
    return true;
}
