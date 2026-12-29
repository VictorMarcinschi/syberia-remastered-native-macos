// rc_resolution.h: the ratios the game accepts and the resolution offered to
// displays that have none of them (the built-in screens of notched MacBooks).
#include "rc_resolution.h"
#include <cstdio>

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
    printf("resolutions: %s\n", bad ? "FAILED" : "ok");
    return bad != 0;
}
