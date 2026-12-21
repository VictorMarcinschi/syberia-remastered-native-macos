// Compiles Metal shader sources the way the Unity player does at load time
// (MTLDevice newLibraryWithSource), so a converted shader is known to build
// before it is written into the game data.
//
//   metal_check file.metal...      one line per file: "ok <file>" or "error <file>: <message>"
//   metal_check -s                 file names from stdin
//   metal_check -b                 sources on stdin, each a u32 length then the
//                                  text; lines name them by index
// Exit status 1 if any file fails. Our code.
#import <Foundation/Foundation.h>
#import <Metal/Metal.h>

int main(int argc, const char **argv) {
    @autoreleasepool {
        id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
        if (!dev) { fprintf(stderr, "no Metal device\n"); return 2; }
        MTLCompileOptions *opt = [MTLCompileOptions new];
        opt.languageVersion = MTLLanguageVersion2_3;
        opt.fastMathEnabled = YES;
        opt.preserveInvariance = YES;   // converted vertex programs mark position invariant
        int bad = 0;
        if (argc == 2 && !strcmp(argv[1], "-b")) {
            for (unsigned long index = 0;; index++) {
                @autoreleasepool {
                    uint32_t n;
                    if (fread(&n, 4, 1, stdin) != 1) break;
                    NSMutableData *d = [NSMutableData dataWithLength:n];
                    if (n && fread(d.mutableBytes, 1, n, stdin) != n) { fprintf(stderr, "truncated input\n"); return 2; }
                    NSString *src = [[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding];
                    NSError *err = nil;
                    id<MTLLibrary> lib = src ? [dev newLibraryWithSource:src options:opt error:&err] : nil;
                    if (!lib) {
                        NSString *m = src ? [err.localizedDescription stringByReplacingOccurrencesOfString:@"\n" withString:@"\\n"] : @"not UTF-8";
                        printf("error %lu: %s\n", index, m.UTF8String);
                        bad++;
                    } else printf("ok %lu\n", index);
                    fflush(stdout);
                }
            }
            return bad ? 1 : 0;
        }
        NSMutableArray<NSString *> *files = [NSMutableArray array];
        for (int i = 1; i < argc; i++) {
            if (!strcmp(argv[i], "-s")) {
                char line[4096];
                while (fgets(line, sizeof line, stdin)) {
                    line[strcspn(line, "\n")] = 0;
                    if (line[0]) [files addObject:@(line)];
                }
            } else [files addObject:@(argv[i])];
        }
        for (NSString *f in files) {
            @autoreleasepool {
                NSError *err = nil;
                NSString *src = [NSString stringWithContentsOfFile:f encoding:NSUTF8StringEncoding error:&err];
                if (!src) { printf("error %s: cannot read\n", f.UTF8String); bad++; continue; }
                id<MTLLibrary> lib = [dev newLibraryWithSource:src options:opt error:&err];
                if (!lib) {
                    NSString *m = [err.localizedDescription stringByReplacingOccurrencesOfString:@"\n" withString:@"\\n"];
                    printf("error %s: %s\n", f.UTF8String, m.UTF8String);
                    bad++;
                } else printf("ok %s\n", f.UTF8String);
                fflush(stdout);
            }
        }
        return bad ? 1 : 0;
    }
}
