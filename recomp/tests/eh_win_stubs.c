// Windows-side stand-ins for the CRT pieces the EH test DLL links against
// (it is built with /nodefaultlib). Only addresses matter: the translator reads
// the tables and the host runtime implements the behavior.
int _fltused = 0;

// The CRT's _CxxThrowException, statically linked as in the game: the
// translator recognizes it by the EH magic and the RaiseException call and
// replaces it with the host thrower.
__declspec(dllimport) void RaiseException(unsigned long code, unsigned long flags, unsigned long n,
                                          const unsigned long long *args);
__declspec(noinline) void _CxxThrowException(void *obj, void *throw_info) {
    unsigned long long args[4] = { 0x19930520, (unsigned long long)obj, (unsigned long long)throw_info, 0 };
    RaiseException(0xE06D7363, 1, 4, args);
}
void __CxxFrameHandler3(void) {}
const void *const type_info_vftable[2] __asm__("??_7type_info@@6B@") = { 0, 0 };
