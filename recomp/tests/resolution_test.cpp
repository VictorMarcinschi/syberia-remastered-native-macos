// rc_resolution.h: the ratios the game accepts, the resolution added for
// displays whose own ratio it drops (the built-in screens of notched MacBooks)
// and the one the game starts at.
#include "rc_resolution.h"
#include <cstdio>
#include <vector>

int main() {
    int bad = 0;
    struct { int w, h; bool ok; } accept[] = {
        {1920, 1080, true}, {2560, 1440, true}, {1440, 900, true}, {1728, 1080, true}, {1512, 945, true},
        {3440, 1440, true}, {2560, 1080, true}, {3840, 1600, true}, {2100, 900, true},
        {1728, 1117, false}, {1512, 982, false}, {1470, 956, false}, {1710, 1107, false}, {1024, 768, false},
        {5120, 1440, false}, {0, 0, false}};
    for (auto &c : accept)
        if (rc_resolution_accepted(c.w, c.h) != c.ok) { printf("FAIL accepted %dx%d\n", c.w, c.h); bad++; }
    struct { int w, h, fw, fh; } fit[] = {
        {1728, 1117, 1728, 1080}, {2056, 1329, 2056, 1285}, {1512, 982, 1512, 945}, {1470, 956, 1464, 915},
        {1710, 1107, 1704, 1065}, {1024, 768, 1024, 640}, {5120, 1440, 2304, 1440}};
    for (auto &c : fit) {
        int w = 0, h = 0;
        if (!rc_resolution_fit(c.w, c.h, &w, &h) || w != c.fw || h != c.fh || !rc_resolution_accepted(w, h)) {
            printf("FAIL fit %dx%d -> %dx%d\n", c.w, c.h, w, h); bad++;
        }
    }
    int w, h;
    if (rc_resolution_fit(0, 0, &w, &h)) { printf("FAIL fit 0x0\n"); bad++; }

    // the list as the game gets it, and the start on a screen of that size in points:
    // it has to be in the list
    const uint32_t hz = 120;
    struct { const char *what; std::vector<RcResolution> in; int w, h; int add_w, add_h; size_t at; int start_w, start_h; } lists[] = {
        {"notch, Retina", {{1728, 1117, 0, 1}, {1920, 1200, hz, 1}, {2336, 1460, hz, 1}, {3456, 2160, hz, 1}},
         1728, 1117, 1728, 1080, 0, 1728, 1080},
        {"notch, points", {{1728, 1117, 0, 1}}, 1728, 1117, 1728, 1080, 0, 1728, 1080},
        {"notch, a mode of its size", {{1728, 1117, hz, 1}}, 1728, 1117, 1728, 1080, 0, 1728, 1080},
        {"between the others", {{1024, 768, hz, 1}, {1280, 800, hz, 1}, {1470, 956, 0, 1}, {2560, 1600, hz, 1}},
         1470, 956, 1464, 915, 2, 1464, 915},
        {"already there", {{1728, 1080, hz, 1}, {1728, 1117, 0, 1}, {3456, 2160, hz, 1}}, 1728, 1117, 0, 0, 0, 1728, 1080},
        {"16:9", {{1280, 720, hz, 1}, {2560, 1440, hz, 1}, {3840, 2160, hz, 1}}, 2560, 1440, 0, 0, 0, 2560, 1440},
        {"16:9, size in points between modes", {{1280, 720, hz, 1}, {2560, 1440, 0, 1}, {3840, 2160, hz, 1}},
         2560, 1440, 0, 0, 0, 2560, 1440}};
    for (auto &c : lists) {
        RcResolution add{}; size_t at = 0;
        bool added = rc_resolution_to_add(c.in.data(), c.in.size(), &add, &at);
        if (added != (c.add_w != 0) || (added && (add.width != c.add_w || add.height != c.add_h || at != c.at))) {
            printf("FAIL %s: added %d %dx%d at %zu\n", c.what, added, add.width, add.height, at); bad++;
        }
        if (added && c.in.back().rate_num != add.rate_num) { printf("FAIL %s: rate %u\n", c.what, add.rate_num); bad++; }
        if (added) c.in.insert(c.in.begin() + at, add);
        int sw = 0, sh = 0, listed = 0;
        rc_resolution_start(c.w, c.h, &sw, &sh);
        for (auto &r : c.in) listed += r.width == sw && r.height == sh;
        if (sw != c.start_w || sh != c.start_h || !listed) { printf("FAIL %s: start %dx%d, listed %d\n", c.what, sw, sh, listed); bad++; }
    }
    printf("resolutions: %s\n", bad ? "FAILED" : "ok");
    return bad != 0;
}
