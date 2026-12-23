// Two things about Unity's Mac player that are put right from inside the
// process (the player loads this library before it starts the game):
//
// - It hands packed videos to AVFoundation as unityvfs://<path> through
//   +[NSURL URLWithString:] without escaping the path, so from a folder with
//   a space in its path the URL is nil and no video plays. Such URLs are
//   escaped here; the player reads the path back unescaped.
// - It keeps the window's size and mode (PlayerPrefs) in ~/Library/Preferences.
//   With SYBERIA_DATA set (tools/recomplauncher.py play) they go in a file
//   under that folder, like everything else the game writes.
#import <Foundation/Foundation.h>
#include <dlfcn.h>
#include <objc/runtime.h>
#include <string.h>

static id (*url_with_string)(id, SEL, NSString *);
static id rc_url_with_string(id self, SEL sel, NSString *s) {
    static NSString *const scheme = @"unityvfs://";
    if ([s hasPrefix:scheme]) {
        NSString *path = [s substringFromIndex:scheme.length];
        s = [scheme stringByAppendingString:
            [path stringByAddingPercentEncodingWithAllowedCharacters:NSCharacterSet.URLPathAllowedCharacterSet]];
    }
    return url_with_string(self, sel, s);
}

static NSUserDefaults *player_prefs;
static id (*standard_user_defaults)(id, SEL);
static id rc_standard_user_defaults(id self, SEL sel) {
    // the player's own calls only: AppKit keeps the real ones
    Dl_info from;
    if (dladdr(__builtin_return_address(0), &from) && from.dli_fname && strstr(from.dli_fname, "/UnityPlayer.dylib"))
        return player_prefs;
    return standard_user_defaults(self, sel);
}

__attribute__((constructor)) static void rc_player_init(void) {
    @autoreleasepool {
        Method m = class_getClassMethod(NSURL.class, @selector(URLWithString:));
        url_with_string = (void *)method_setImplementation(m, (IMP)rc_url_with_string);

        const char *data = getenv("SYBERIA_DATA");
        if (!data || data[0] != '/') return;
        NSString *dir = [@(data) stringByAppendingPathComponent:@"preferences"];
        [NSFileManager.defaultManager createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
        // an absolute path as the suite name is a preferences file at that path
        player_prefs = [[NSUserDefaults alloc] initWithSuiteName:[dir stringByAppendingPathComponent:@"player"]];
        if (!player_prefs) return;
        m = class_getClassMethod(NSUserDefaults.class, @selector(standardUserDefaults));
        standard_user_defaults = (void *)method_setImplementation(m, (IMP)rc_standard_user_defaults);
    }
}
