# Porting design

## What the game is made of

Numbers from `tools/analyze.py` on GOG build `20251216_1710_SyberiaHD_gog`:

| Part | Facts | Plan |
|---|---|---|
| Engine | Unity **2022.3.62f2**, `UnityPlayer.dll` (29.6 MB, 93,760 functions, D3D11) | Don't translate it. Use Unity's own macOS arm64 player of the **same version**, which already draws with Metal |
| Game code | `GameAssembly.dll` (IL2CPP, 48.9 MB, 159,169 functions from `.pdata`) | Split it in two (below) |
| ↳ IL2CPP runtime | `.text` section: 27,829 functions, 4.2 MB (libil2cpp, GC, Brotli and so on) | Don't translate it. Build it natively from the libil2cpp source that ships with the Unity editor |
| ↳ Generated game code | `il2cpp` section: 131,340 functions, 31.5 MB, 8.46 M instructions | **Translate it ahead of time, x86-64 → C → arm64** |
| Metadata | `global-metadata.dat` v31 | Same on every platform; use as is |
| Shaders | D3D11 bytecode only (it's a Windows build) | Translate DXBC → SPIR-V → MSL |
| Assets | Unity serialized files, about 12 GB | Same format on Mac; patch the target-platform field and check texture formats |
| Plugins | FMOD Studio, Resonance Audio, Meta XR Audio, Galaxy, Xbox GDK, AxelF | Replace, rebuild or stub (see the report) |

The game code turned out to be a good fit for translation:

- Instruction mix: 89% integer and control flow, 11% SSE (scalar and packed
  float), 202 x87 instructions, 4 AVX. SSE maps one to one onto NEON
  (sse2neon or SIMDe), and no AVX emulation is needed.
- Only 10 `gs:` accesses (Windows TEB/TLS) in the generated code.
- The generated code imports almost nothing from Windows. All 225 Win32 imports
  belong to the runtime part, and that part gets rebuilt natively anyway.
- `.pdata` gives exact start and end addresses for every function that has
  unwind data. Leaf functions have none, so the translator also finds entries
  from exports, relocated pointers, direct call targets, address-taken `lea`
  targets and recovered jump tables.

## Why "decompile to C++/Rust" means static recompilation here

Running a decompiler (Ghidra, Hex-Rays, RetDec) over 131k functions gives
pseudo-C that doesn't compile without editing thousands of functions by hand.
The approach that works at this scale is **mechanical static recompilation**,
as used by N64Recomp and XenonRecomp: every machine instruction becomes a
line of C that acts on an explicit CPU-state struct. The output is ugly but
correct by construction, and clang turns it into fast arm64 code. Readable
C++ or Rust can come later, one function at a time, for the hot spots.

The translator runs **on your machine at build time**, reading your
`GameAssembly.dll`. Its output goes into the work directory, never into this
repo.

## Stages

### 3. Engine (user-supplied Unity)

You install, under your own Unity account and Unity's terms:

- Unity Hub, then editor **2022.3.62f2** with the **Mac Build Support (IL2CPP)** module

From that install the build uses:

- the macOS arm64 IL2CPP player variation (`UnityPlayer.dylib`, plus the app template)
- `il2cpp/libil2cpp` (runtime source) and `il2cpp/external` (Boehm GC, Brotli and so on)

Tasks:

- [x] `tools/find_unity.sh`: locate the editor and check its version and modules
      (changeset `7670c08855a9`, Hub link `unityhub://2022.3.62f2/7670c08855a9`)
- [x] `tools/build_libil2cpp.sh`: builds the runtime natively for arm64 by
      running Unity's own IL2CPP on a tiny probe assembly
      (`tools/il2cpp-probe/Probe.cs`), so the flags match a real Mac player
      build exactly. Output: `<work>/libil2cpp/GameAssembly.dylib` (28 MB,
      arm64) and the exact flags in `<work>/libil2cpp/libil2cpp-flags.txt`.
      It exports 241 `il2cpp_*` API functions, the same count as the game's
      Windows `GameAssembly.dll`. It uses the game's IL2CPP settings: null
      checks, array bounds checks, and, because the game's `boot.config` sets
      a GC time slice, the incremental GC with write barriers
      (`IL2CPP_ENABLE_WRITE_BARRIERS=1`). Without write barriers, the second
      most-called runtime function in the game would have no counterpart.
      - Hidden option needed: `--baselib-directory=<MacStandaloneSupport>`.
        Without it the link looks for `il2cpp/build/baselib/release_macos_arm64/baselib.a`,
        which isn't installed.
- [x] `tools/check_layouts.py`: compares runtime struct layouts for Windows
      x64 (clang, MSVC ABI, using small C-header stand-ins) against macOS arm64.
      Result: 156 records compared, **all 38 critical structs identical**
      (`Il2CppClass`, `Il2CppObject`, `MethodInfo`, `Il2CppArray`,
      `Il2CppString`, `Il2CppDelegate`, `Il2CppException`,
      `Il2CppCodeRegistration`, …). So translated code can read the native
      runtime's structures at the original offsets with no remapping.
      - Caveat: this compares the headers as clang lays them out for each
        target, not the game binary itself. Clang's MSVC-ABI layout matches
        MSVC for these plain structs, but stage 4 should still confirm a few
        offsets against real field accesses in the game's code.

Notes for stage 4:

- Unity on macOS cannot build IL2CPP players for Windows (that needs MSVC),
  so step 1 below (getting a `GameAssembly.pdb` from an empty Windows build)
  needs a Windows machine or VM with Unity 2022.3.62f2 and Visual Studio.
  Fallback: name runtime functions from the 241 exports plus string
  references, using the native build here as the reference.
- The Mac player is `MacStandaloneSupport/Variations/macos_arm64_player_nondevelopment_il2cpp/UnityPlayer.app`
  (engine in `Contents/Frameworks/UnityPlayer.dylib`). It loads a
  `GameAssembly.dylib` that sits next to it, so stage 4's output plugs in there.

### 4. Code translation (the core)

1. **Name the runtime functions** (runtime binding): built, as
   `tools/build_match_probe.sh`, `recomp/bind_runtime.py`,
   `recomp/runtime_graph.py` and `recomp/prototypes.py`. There is no PDB for
   the game, and a Windows PDB of our own would need a Windows machine, so
   names come from the symbolized arm64 runtime instead:
   - **Probe.** Unity's IL2CPP converts every assembly the game shares with
     the Unity install (mscorlib, System*, the UnityEngine modules: 44, plus
     their references) for macOS arm64, with the game's own settings: null
     checks, array bounds checks, and write barriers, because the game's
     `boot.config` turns on the incremental GC. The result is about 33,500
     methods that exist in both builds, paired by identity from each side's
     `global-metadata.dat` (type, name, parameter names).
   - **Votes.** In each method pair, the calls into the runtime are lined up
     (by position, then by gaps between known calls, then by call count, then
     by presence) and each aligned call votes "Windows address W is native
     function S".
   - **Call graph.** The runtime's own code is matched as well:
     - Anchors are exported names, string literals referenced by exactly one
       function on each side (with build paths normalized), and strong votes.
     - Matches spread through the callees of matched pairs, top-down (gaps
       between matched callees) and bottom-up (a function whose callees are
       all matched).
     - More anchors with proof: what an exported API function jumps to is
       the native export's own tail callee (`il2cpp_array_new_full` jumps to
       `Array::NewFull`), and an internal call's body is the runtime function
       of the same name (see step 5). Exports are graph roots too, so stubs
       without unwind info that game code never calls are still read.
     - **Neighbourhoods**: some regions are islands that positional
       alignment can't reach, because MSVC and clang inlined their edges
       differently. One example is the generic-method code
       (`GenericMethod::GetMethod` and its callers). Candidates for an
       unmatched Windows function come from the native callers and callees
       (two levels down: clang inlines more) of its matched neighbours'
       twins. A pair scores a point per matched callee that agrees, the
       share of matched callers that agree (at most 3, so hubs such as
       fail-fast helpers don't add up coincidences), and shared strings,
       minus a size mismatch. Pairs are kept when each side is the other's
       clear best and the native source file is among those of the matched
       functions next to it by address (MSVC lays `.text` out by object
       file). Holding out 30% of the proven anchors and matching again
       recovers 60–70% of them; every one that differs is a thin wrapper
       paired with the function it forwards to (`GarbageCollector::Disable`
       and `GC_disable`), an equivalent call.
     - libc++'s `std::` is never a target: the Windows side uses MSVC's STL,
       whose objects have another layout.
     - Native callees are read through clang's outlined and `.cold` parts.
       Windows functions are read with MSVC's chained (split-off) fragments
       folded back in, and frameless leaf functions without unwind info are
       walked up to the next function start.
   - **Validation.** A pair is dropped in any of these cases:
     - its matched callees mostly disagree, allowing two levels of inlining
     - the Windows function calls another function that carries the same
       native name (it's a wrapper)
     - a pointer parameter of the native function is read as an 8, 16 or
       32-bit register on the Windows side
     The C++ EH ABI, clang's synthesized calls (`bzero`, stack protector,
     unwinder) and terminate paths are never binding targets: positional
     votes tend to pair them with unrelated MSVC helpers in the same cold
     paths.
   - **Helpers outside the calling convention** are never matched: a
     Windows function that reads `rax` before writing it (MSVC's `__chkstk`
     takes its size there, and mid-function fragments read their parent's
     registers) can't be replaced by any C function. Positional alignment
     had paired `__chkstk` with `String::GetHash`, which crashed the player
     as soon as prototypes made it a bridge.
   - **Addresses inside another function** are never matched either: a cold
     fragment, an address that is not 16-byte aligned without being a
     function start of its own (MSVC aligns x64 functions to 16), or one
     strictly inside another function's unwind range. Code jumps there
     within its parent's frame, so a call can't replace it. Only proven
     bindings (export jump targets, icall bodies) may sit off a function
     start. Cold fragments also hand their strings to their parent, so
     string anchors land on the function itself.
   - **Result** (`<work>/bind/runtime_map.json`):
     - 1,492 runtime functions matched in all (690 before the proven anchors
       and neighbourhoods).
     - Game code makes 990,292 calls into `.text`, to 2,714 distinct
       functions. What each call site may do:
       - bound, 98.24%: a matched runtime function, translated game code
         (MSVC put COMDAT copies of generated methods at the start of
         `.text`; the code registration's last method pointer there marks
         where the runtime starts), or host code (`_CxxThrowException`,
         the CRT math named by behavior below).
       - pure, 1.72%: functions that touch only their arguments, such as
         `__chkstk`, `memset`/`memcpy` or header templates. The translated
         copy is safe.
       - unsafe, 0.04% (431 call sites, 87 functions): functions that reach
         Windows runtime state or Win32 that nothing binds yet, mostly
         sockets, threads and file-system wrappers.
     - Not state: CPU feature flags (written only by code that runs
       `cpuid`, never address-taken; their file values select the baseline
       SSE2 paths) and the `/GS` stack cookie (compared only with itself).
       The CRT's `_raise_exc` reaches `RaiseException` only for an unmasked
       floating-point exception, which never happens with the default masks.
     - Checks the matcher did not use to accept pairs:
       - the matched callees of a pair agree in 94.0% of cases
       - pairs with string literals on both sides share one in 84 of 88
       - the register widths the Windows code reads for its arguments agree
         with the native parameter types in 730 of 737 checkable pairs
   - **The C runtime's math functions** (`recomp/crt_bind.py`,
     `recomp/crt_probe.c`): `sin`, `powf` and the like have no names, and
     their call graphs (shared error handlers, no strings) can't tell them
     apart. Their translated copies don't work either: some use x87, some
     pick an FMA or SSE2 variant through a pointer that CRT start-up would
     have set, and their error path decodes an uninitialized start-up
     global to decide whether a `_matherr` handler exists, then calls the
     garbage pointer. So each candidate is run, translated, on 20 inputs,
     each in a forked child, next to native libm. A candidate is named when
     every completed input agrees with exactly one libm function within a
     few ulp. 30 functions are named this way (`sin`, `cosf`, `pow`, `fmodf`,
     `atan2`, ...) with no ambiguity, and become calls into libm.
     `build_game.sh` runs this after linking.
   - **Prototypes** (`<work>/bind/prototypes.json`):
     - Read from the DWARF of the probe build. Inline-only functions are
       resolved through their abstract origin, and libc functions get
       standard prototypes.
     - Each parameter and return value gets an ABI class (int, pointer, f32,
       f64, record by value) plus notes for the bridge (records passed or
       returned by value, more than 4 parameters, variadic).
     - Coverage: 671 of 690 matched functions, including 209 of the 216 that
       game code calls. Some libil2cpp lump files have no DWARF; those few
       need their declarations compiled separately.
   - Things found on the way, which any similar port will hit:
     - MSVC's identical-code folding gives one address several names
     - whole-program optimization reorders functions, so address order is no
       signal
     - clang removes bounds checks it can prove, and merges a function's
       noreturn throws into one call
     - inline templates such as `InterfaceActionInvoker0::Invoke` are
       out-of-line copies in `.text` but inlined natively. Binding one to the
       function it calls would be wrong, and the wrapper check exists for
       that reason.
2. **Name the game functions.** Run Cpp2IL or Il2CppDumper on metadata v31 to
   map each `il2cpp` function address to its C# method and signature. That's
   needed for debugging, for ABI thunks (step 5) and for hand-written
   replacements.
3. **Translator**: built, as `recomp/x64recomp.py` (Python + iced-x86) with
   `recomp/runtime/`:
   - one C function per entry point: `int F_<va>(Ctx *c)`
   - registers are C locals inside a function and live in `Ctx` across calls.
     Flags are local booleans computed at each instruction, and clang deletes
     the ones nothing reads. Code entered by a jump from another translated
     function can read flags its parent set: MSVC's cold fragments sometimes
     start with `je`. The translator finds the flags each entry reads before
     writing them (`Program.flags_in`, a walk over its paths). Jumps to it
     store them in `Ctx.fl`, and it loads them on entry. Without this, the
     parser in the game's `String.Format` (a fragment starting with `je`)
     skipped its end check and read past the string, so every formatted
     message threw `IndexOutOfRangeException` (test: `t_flags_jump`).
   - a function's code is decoded from its entry and emitted in address
     order. Two cases needed care:
     - code that falls through into another function's start (MSVC splits a
       function where a chained `.pdata` chunk begins) continues there with
       a tail call instead of decoding a copy. The copy had carried a
       `switch` whose cases all lay outside it: a coroutine's `MoveNext`
       stopped at "indirect call to untranslated address" (test:
       `t_fall_switch`). Table targets in another function also leave by a
       tail call instead of being dropped. A bounded table may have cases
       in another `.pdata` function: MSVC moves cold cases and the default
       branch into chunks. Such a table used to be rejected as a whole, which
       left the `switch` with no cases (test: `t_split_switch`). MSVC's
       two-level `switch` is recognized too: a byte table picks the case and
       a dword table maps it to an address (test: `t_two_level`). So are
       tables indexed off an image base that MSVC loaded into a register
       somewhere else in the function. The base is then guessed, and kept
       only if the bound check is found and every case is nearby unwindable
       code (test: `t_base_reg`). Bound checks on a copy of the index also
       count. When a switch is split across chunks, with the bound check and
       `lea` in the chunk that falls into the one with the `jmp`, the
       recovery looks back into that chunk (test: `t_chunk_switch`). The
       translator lists any `jmp reg` that looks like a table jump (an
       `add reg, base` just before it) but has no recovered table
       (`unrecovered_jump_tables` in `stats.json`), so they show up at build
       time instead of one launch at a time.
     - code below the entry, such as `RuntimeTypeHandle.CanCastTo`, which
       swaps its arguments and jumps back to the icall at a lower address.
       The body starts with `goto` to the entry. Before this, it ran from
       the jump, so every `Type.IsAssignableFrom` asked the reverse question
       (test: `t_back_entry`).
   - memory access goes straight to host memory. The user's DLL is mapped
     anywhere at launch and relocated, because on Apple Silicon its preferred
     base `0x180000000` is inside the dyld shared cache. `.rdata` and `.data`
     come from the DLL at launch and are never stored.
   - direct calls become C calls (the guest return address is pushed, so stack
     arguments sit where the callee expects them). Indirect calls go through
     an address → function table. Calls into Windows imports reach named
     stubs, so an unimplemented import fails with its name.
   - jump tables are recovered by working backwards from `jmp reg`. Both the
     clang form (entries relative to the table) and the MSVC form (entries
     relative to the image base) work, and a table becomes a C `switch` over
     local labels.
   - untranslatable instructions become a trap that names the instruction and
     its address
   - tested with `recomp/tests/run.sh`: our own C test cases, built as a Windows
     x64 DLL, translated, rebuilt for arm64, and compared with the same C
     compiled natively. 29 cases pass, about 76,000 comparisons per build
     with no mismatches. 28 of them were run at -O0, -O1, -O2, -Os and -O2
     with SSE4.1/BMI; the SSE lane case (`t_sse_lanes`) was added later and
     has been run at -O0 and -O2.
   - not yet handled: x87, AVX and `bt` on memory bit strings (C++ exceptions:
     step 4). Guest code relies on x86's strong (TSO) memory ordering while
     Apple Silicon is weakly ordered. That matters only for lock-free code
     without `lock` prefixes, which IL2CPP emits for C# `volatile`.
   - **result on the game** (`recomp/build_game.sh`): 247,910 entry points
     and 12.90 M instructions, translated in about 95 s. The count includes
     the cold fragments that MSVC splits off and describes with chained
     unwind info, about a quarter of all `.pdata` entries. Translating a
     fragment as its own function is still correct, because every register
     is in `Ctx` at the jump and the stack is shared.
     - `il2cpp` section (game code): 212,843 functions, **99.98% with no
       unsupported instruction**. Nearly all of the leftovers are privileged
       I/O instructions or invalid encodings, which means a relocated pointer
       that isn't really code got decoded. A handful of x87 instructions
       remain.
     - `.text` (Windows IL2CPP runtime and C library, reached by calls from
       game code, exception funclets, and functions the code registration's
       tables point at): 35,067 functions, 99.89% clean. Its AVX/FMA math paths are
       untranslated, but this half is meant to be replaced by the native
       runtime anyway.
     - all 172 generated files (C, plus C++ files holding the 6,096
       functions with exception tables) compile for arm64 (`-O2`, about
       7 min on 10 cores) and link with the runtime and the native libil2cpp
       into a 254 MB
       `libgame_recomp.dylib` with no unresolved symbols.
       `recomp/tests/smoke_game.c` loads the real `GameAssembly.dll` through
       the runtime (relocated to wherever macOS maps it) and resolves every
       function by address. No game code is executed yet. (Before exception
       support there were 223,061 entry points. Catch continuations had been
       translated as separate functions; they are now resumed inside their
       parent functions.)
4. **Exceptions**: built, as `recomp/ehinfo.py` and
   `recomp/runtime/rc_eh.{h,cpp}`. IL2CPP throws every managed exception as
   the MSVC C++ exception `Il2CppExceptionWrapper`.
   - tables: `ehinfo.py` reads both MSVC encodings into one model: ip → state
     map, unwind map (cleanup funclets), and try blocks with their catch
     handlers. FH3 is what clang emits (the tests); FH4, the compressed one,
     is what the game uses. Handlers are recognized by whether their data
     parses, not by address.
   - in the game, 6,960 functions use `__CxxFrameHandler4`, all of which
     parse. That covers 7,280 try blocks and 7,281 handlers (7,243 catch
     `Il2CppExceptionWrapper&`, 35 `catch(...)`, 3 thread abort), 6,038
     cleanups and 36,705 ip-map entries. Structural checks pass: states are in
     range, unwind links only point backwards, inner tries come first, and
     funclets are function starts. The exceptions are 403 cleanup actions that
     are tiny `lea rcx; jmp` stubs without `.pdata`; they are translated as
     ordinary functions.
   - model: every exception is a host C++ exception.
     - `_CxxThrowException` is replaced by `rc_cxx_throw`. The game links the
       CRT statically, so there is no import to bind. The translator finds
       the copy in the image instead: a function that loads the EH magic
       `0x19930520` and calls `RaiseException` through the IAT (one match in
       the game, `0x1803f4f08`). It then emits that function as a call to the
       host. DLLs that import it get the import bound. A guest throw of
       `Il2CppExceptionWrapper` becomes a host throw of the same type, so the
       native runtime and translated code catch each other's managed
       exceptions. Other types travel as a copy of the object plus its
       ThrowInfo, and match by the catchable-type list (`catch (Base&)` takes
       a `Derived`).
     - a function with EH tables is emitted as C++ (`eh_*.cpp`). Its body runs
       inside one `try`, and the EH state is stored before each call; MSVC
       looks the state up by return address.
     - its `catch (...)` calls `rc_eh_dispatch`, which applies the MSVC rules
       to that frame: innermost try first, unwind to the try's state, fill the
       catch object relative to the establisher frame (frame register −
       16·offset, or rsp), and run the translated catch funclet on the guest
       stack with `rdx` = frame. It then resumes the body at the continuation
       the funclet returns, through a `switch` over the continuation labels
       (taken from the tables and from the funclets' `lea rax`). If no
       handler matches, it runs the cleanups and rethrows.
     - FH4 can record a catch block's continuations in the tables (up to
       two). The funclet then returns an index into them, not an address:
       the game's funclets end in `mov rax, 0; ret`. The emitted handler
       tables carry those continuations, and `rc_eh_dispatch` maps an index
       below their count to its address. Before this, an index of 0 restarted
       the function from its entry with its frame still allocated. The first
       managed exception the player caught came back 104 bytes short on the
       stack. clang-cl emits only FH3, so `tests/eh_fh4_test.cpp` drives
       `rc_eh_dispatch` with hand-built FH4 handler tables.
     - catch funclets that share their parent's tables (FH3) get their own
       scope: the parent frame is read through `dispFrame`, only tries nested
       in their catch block apply, and unwinding stops at the enclosing try.
     - a throw out of a catch funclet goes to the tries around that try.
       `throw;` rethrows the current host exception.
     - frames without EH tables are plain C built with unwind tables, which
       the host unwinder passes through. `rc_invoke` restores the guest stack
       pointer when an exception leaves the guest.
   - tested by the second half of `recomp/tests/run.sh`, using our own
     `tests/eh_cases.cpp` built as a Windows DLL against stub import
     libraries, with a statically linked thrower as in the game. It covers typed and `catch(...)` handlers, destructors on the
     unwind path, `throw;`, throws from and nested try blocks inside catch
     blocks, base-class catches, exceptions thrown by the host into guest
     code, guest exceptions escaping to the host, and repeated throws in a
     loop. 2,048 comparisons against the same code compiled natively, 0
     mismatches at `-O0` and `-O2`.
   - not handled:
     - SEH `__try/__except` (`__C_specific_handler`, only in the Windows
       runtime half in `.text`, which is replaced by the native runtime);
     - copy constructors of non-wrapper exception objects (copied bytewise;
       IL2CPP only throws the wrapper);
     - `noexcept` termination.
   - still to confirm when the native libil2cpp is linked in: that its
     `Il2CppExceptionWrapper` and the one in `rc_eh.cpp` count as one C++
     type. In the game dylib the type_info is a hidden (non-unique) symbol,
     and Apple's arm64 C++ ABI compares such type_infos by name string, so
     they should match.
   - game build: 6,096 functions emitted as C++ with 8,346 continuation
     labels, every continuation inside its EH function. `_CxxThrowException`
     at `0x1803f4f08` is replaced, and the smoke test still resolves all
     222,635 functions.
5. **ABI bridge**: guest → host runtime calls and host → guest runtime
   callbacks are built, as `recomp/bridge.py`, `recomp/codereg.py`,
   `tools/build_bridge_native.sh`, `recomp/runtime/rc_tramp.c` and
   `recomp/runtime/rc_il2cpp.cpp`. Translated code uses the Windows x64
   convention; native code uses AAPCS64.
   - **guest → host** (`bridge.py` writes `<work>/bind/bridge.json`;
     `x64recomp.py --bridge` uses it):
     - every runtime function that game code calls and the binding named
       becomes a thunk instead of translated Windows code. The thunk reads
       the arguments by position (`rcx`/`rdx`/`r8`/`r9` or `xmm0`–`3`, then
       `[rsp+8+8·i]`) and calls the native function through a typed
       declaration bound to its symbol, so clang does the AAPCS64 side,
       including Apple's caller-side extension of 8- and 16-bit arguments.
       The result goes back to `rax` or `xmm0`, and the thunk pops the
       return address.
     - function-pointer parameters (`Il2CppMethodPointer`, `…Func`) are
       passed as host trampolines (below).
     - game: 208 thunks covering 922,236 of the 922,256 bound call sites.
       Six of them are IL2CPP codegen-header inlines (`NullCheck`,
       `il2cpp_codegen_runtime_class_init_inline`, the `Castclass` family);
       `bridge.py` generates out-of-line `extern "C"` wrappers for those,
       built against Unity's libil2cpp headers. Nine functions (20 call
       sites) become a trap that names the function: records by value
       (`std::string` returns, whose layout differs between MSVC and libc++)
       and icalls without a prototype. Running their translated Windows copy
       would act on the Windows runtime's own globals, which nothing
       initializes.
     - the native runtime is the stage 3 build, packed by
       `build_bridge_native.sh` into `<work>/native/libil2cpp_rt.a`: its 129
       runtime objects, without the probe assemblies' generated code, plus
       baselib. It is force-loaded so the `il2cpp_*` API is exported for
       UnityPlayer.
   - **host → guest** (`rc_tramp.c`): the native runtime calls game code only
     through function pointers in the code registration:
     - invokers (`Runtime::Invoke`, the only way it runs managed methods),
     - module initializers,
     - struct marshal, cleanup and CCW functions,
     - reverse P/Invoke wrappers.

     `rc_tramp_for()` hands out one of 32,768 precompiled host functions
     bound to a guest function. Each takes six integer arguments and calls
     the guest with the Windows convention, which covers every pointer-only
     signature in that list. When a trampoline address comes back into
     translated code and is called there, the call is redirected to the guest
     function.
   - **registration**: `codereg.py` finds the game's `Il2CppCodeRegistration`
     from data alone (module-name string → module → module array →
     registration), and with it the code that registers it:
     `s_Il2CppCodegenRegistration` (`0x18015c740`), which jumps to
     `il2cpp_codegen_register` (`0x1803c0f00`). The game has 127 modules,
     20,733 invokers, 1,195 interop entries and 147 reverse P/Invoke
     wrappers. The tables point at 127,383 distinct functions, 23,718 of
     them in `.text` (MSVC folds identical functions across sections). All
     of them are passed to the translator as seeds, because only the tables
     reach them. The bridge routes `il2cpp_codegen_register` to
     `rc_il2cpp_codegen_register`, which swaps the invokers, module
     initializers and marshal functions for trampolines and then calls the
     native register. The runtime's `g_CodegenRegistration` (which generated
     code would normally define) runs the game's registration function.
   - tested by the third part of `recomp/tests/run.sh`. Our own
     `tests/bridge_cases.c` calls `tests/bridge_callees.c` through thunks
     generated from `tests/bridge_cases.json`, and the results are compared
     with the all-native build. The cases cover narrow integers, floats in
     xmm positions, mixed and stack arguments (up to 10), float/bool/16-bit
     returns, memory written through pointers, native code calling a
     five-argument guest callback twice, and a trampoline returned to guest
     code and called there. With the seven icall cases (below): 36,000
     comparisons, 0 mismatches at `-O0` and `-O2`.
   - **boot probe** (`recomp/tests/boot_game.c`): loads the user's DLL into
     the game library and calls the native `il2cpp_init` on the game's own
     `global-metadata.dat`. The runtime runs the translated registration
     function, which converts 20,733 invokers, 1,195 interop entries and 127
     module initializers to 8,317 distinct trampolines and registers the
     tables. `il2cpp_init` returns success with all 127 assemblies loaded,
     after 31 calls into translated game code. This is the first time
     translated game code has run.
   - **internal calls** (`recomp/icalls.py`, `recomp/tests/icall_dump.h`):
     game code reaches engine functions by name, through
     `il2cpp_codegen_resolve_icall("UnityEngine.Transform::get_position_Injected(UnityEngine.Vector3&)")`,
     and calls the result with the Windows convention. The native resolver
     returns an arm64 function (registered by UnityPlayer or the runtime).
     The bridge routes the resolver to `rc_codegen_resolve_icall`, which
     returns a host stub instead: an address in a region of the runtime
     that translated code calls like any function pointer. The stub runs a
     thunk for the icall's signature with the native function as data.
     - the signatures come from the game's own metadata. `boot_game --icalls`
       starts the native runtime on it and writes every InternalCall method
       with the C shape IL2CPP gives it, struct layouts included, to
       `<work>/bind/icalls.jsonl`. `icalls.py` writes typed thunks from that.
       Value types are passed in a register only when their size is 1, 2, 4
       or 8 bytes (MSVC); otherwise they go through a pointer, and returned
       ones through a hidden first argument.
     - game: 2,615 internal calls with 372 distinct signatures, which covers
       every one of the 2,216 names in the game's code. Unity's bindings
       pass value types by reference (`_Injected`): only one icall takes one
       by value (`String::.ctor(ReadOnlySpan<char>)`, 16 bytes).
     - `build_game.sh` runs the dump and regenerates the thunks when the DLL
       is newer than the dump, then relinks.
     - tested in the bridge part of `run.sh` with seven icalls of our own.
       They cover the cases where MSVC and AAPCS64 differ the most: 12-byte
       float structs returned through a hidden pointer on Windows and in
       s0–s2 on arm64, `{float, float}` in an integer register on Windows
       and s0/s1 on arm64, a 16-byte struct by pointer on Windows and in
       x0/x1 on arm64, floats on the stack, and nested type names.
   - **the runtime's own internal calls** (`recomp/icall_bind.py`): IL2CPP
     links the runtime's icalls (mscorlib, System) directly. The generated
     method is `return il2cpp::icalls::mscorlib::System::String::FastAllocateString(length);`,
     a jump into the runtime. The runtime binding names only functions with
     enough call-pattern evidence, so many of these ran as translated Windows
     runtime code, against the Windows runtime's globals. The first one hit
     in the player was `System.GC::register_ephemeron_array`, which ran the
     Windows copy of the garbage collector's allocator. Now they come from the
     metadata: the method pointer (module of the icall's image, row of its
     token), followed through its jumps, gives the Windows implementation;
     the native one is the runtime function with the same name under
     `il2cpp::icalls::<assembly>::` and compatible parameter kinds.
     - 312 Windows functions bound this way; 63 agree with the earlier
       binding.
     - Where the two disagree, the metadata wins, because the jump chain
       proves the code is the icall's body. That fixed one real error: call
       patterns had taken `Math.Round` for `modf`, its first callee, so 173
       call sites called `modf` with the wrong arguments. The other
       disagreements are tail calls (`FastAllocateString` into
       `String::NewSize`) or identical functions the linker folded.
     - 15 overloads exist natively only inline (`Interlocked` on
       `double`/`float`), so their translated code stays; it is pure.
   - **the exported API** (`recomp/api_bind.py`): the DLL exports the
     embedding API (`il2cpp_*`), and each export has a native twin with the
     signature in Unity's `il2cpp-api-functions.h`. Many exports are a jump
     to the function that does the work, which generated code calls
     directly. The next unbound function hit in the player was
     `Array::NewFull`, which ran the Windows allocator: it has 41 call sites,
     too few to vote, but it is `il2cpp_array_new_full`'s jump target.
     - 219 exports and 146 jump targets are bound. The 22 exports left out
       take callbacks or variadic arguments.
     - The same proof rule applies: 32 vote names were replaced. One was a
       real error: the body of `il2cpp_class_get_methods` had been taken for
       `GetMethodFromNameFlagsAndSig`. The rest are identical getters the
       linker folded together.
     - In all, 737 runtime functions are bridged (208 before these two
       sources) and 7 trap.
   - not done yet:
     - P/Invoke into plugins (`il2cpp_codegen_resolve_pinvoke` returns
       native functions; they need the same treatment, with the marshaled
       signatures). Windows system functions are done (host shims, below);
     - reverse P/Invoke wrappers, which native code calls with arbitrary C
       signatures, floats included;
     - the 1.3% of runtime call sites that go to Windows runtime code that
       touches global state (`unsafe` in the binding).
6. **Link and load with the Mac player**: started, as `tools/make_app.sh`.
   The game library (translated code + native libil2cpp + icall thunks)
   becomes `Contents/Frameworks/GameAssembly.dylib` in an app laid out as
   Unity's own `MacPlayer.xcodeproj` lays it out: Unity's arm64 IL2CPP player
   from your Unity install, and your data symlinked into
   `Contents/Resources/Data`. When UnityPlayer opens the library, a
   constructor maps `GameAssembly.dll` from beside it (a symlink to your
   copy), so nothing calls the recompiler first.
   - the data was built for Direct3D: BuildSettings lists D3D12 and D3D11,
     and the player sets its window up for the first API in that list it
     supports, else for the Null device. Stage 5's converter lists Metal
     there instead (before that, `-force-metal -force-gfx-without-build`
     created a Metal device, but the window never got its Metal layer and
     the first frame crashed in `SetBackBufferColorDepthSurface`). The engine's
     built-in resources come from the Mac player, where its
     `UnityPlayer.app` keeps them (`Contents/Resources/unity default resources`).
   - **how far it gets**:
     1. the library loads; `il2cpp_init` succeeds inside the player, with
        the translated code registration;
     2. the engine starts (2022.3.62f2) on the Metal device (Apple M1 Pro);
     3. UnityPlayer invokes managed code, and the game's static constructors
        run in translated code, calling engine icalls through the thunks;
     4. the game's HDRP shaders load with their converted Metal programs
        (stage 5); only the Graphy FPS overlay is reported unsupported.
   - fixed on the way:
     - translator: the jump tables of the CRT's `memset`, whose image base is
       loaded once at the entry and whose bound check is on another
       register;
     - `cvtpd2dq`, `cvtps2dq`, `cmppd`, `pshuflw`/`pshufhw`,
       `pextrw`/`pinsrw`/`pextrq`/`pinsrq`, `pmulhuw`, `pcmpeqq` and
       `lock cmpxchg16b`, tested by `t_sse_lanes` in `tests/cases.c`;
     - the runtime functions bound from the exports and the icall metadata
       (above).
   - **where it stops now**: call-graph alignment (runtime binding, below)
     named the runtime functions behind the SRW-lock and garbage-collector
     stops. Every matched function with a prototype is now bridged, not only
     those game code calls: translated runtime wrappers that MSVC kept, such
     as `GetGenericVirtualMethod` in front of `GenericMethod::GetMethod`, call
     them too (1,350 bridged, 14 traps). The next stops were translator
     and runtime bugs, each with a test now. In order:
     - FH4 continuation indexes;
     - flags carried across jumps;
     - chunk fall-through;
     - code below a function's entry;
     - jump tables (split across chunks, two-level, image base in a
       register);
     - the P/Invoke module name;
     - callee-saved registers after an exception crosses the host.

     The player now gets through `GameManager` start-up and logs "Main
     loading finished, entering main game loop". The audio and
     platform-services modules fail cleanly with `DllNotFoundException`
     (stage 6). With the converted shaders and Metal in BuildSettings
     (stage 5), it no longer crashes at the first frame: it keeps running
     its player loop and HDRP starts up. The class library was compiled for
     Windows: `System.Random` seeds itself through `BCrypt.dll`, and the save
     system checks and creates its folder through `kernel32.dll`. Those
     P/Invokes now run host shims (below), so `Random`, HDRP's `BlueNoise`
     and save loading work ("No Save" on a fresh install, as expected).
     Stripped compute kernels (HDRP's `ClearDebugBuffer`) now keep a Metal
     variant, so `FindKernel` no longer throws every frame.
     The game loop now runs (about 13,900 frames in one run, no errors
     logged), but the window stays black: the intro
     (`VideoSplashScreenIntro.IntroVideoRoutine`) first loads an FMOD bank
     (`LoadAudioBank`), which throws `SystemNotInitializedException` because
     `fmodstudio.dll` (FMOD Studio 2.02.21) is a Windows plugin. The
     exception ends the intro coroutine, so the camera fade, forced opaque
     when the audio module failed, never lifts.
     With FMOD for Mac bridged (stage 6) the audio module starts, the intro
     videos play and the fade lifts: **the game reaches its profile-select
     menu**, rendered with Metal, and keeps running. Three things were in the
     way:
     - FMOD for Unity loads the plugins its settings list and treats a failed
       load as fatal. The game lists `MetaXRAudioFMOD` (Meta's spatializer,
       Windows-only here, and named by no bank), so `System::loadPlugin` is
       intercepted: a Mac build beside the game library is used, a missing
       one is skipped with a warning.
     - FMOD calls the game's callbacks from its own threads. The reverse
       P/Invoke wrappers attach the thread with
       `il2cpp::vm::ScopedThreadAttacher`, whose constructor was bound but
       whose destructor wasn't (the Windows build inlines the detach, so the
       call graph never reached it), and the translated destructor crashed.
       `bind_runtime.py` now binds a destructor by pairing it with its bound
       constructor on the same stack slot (148 wrappers agree).
     - Unity's Mac player hands packed videos to AVFoundation as
       `unityvfs://<path>` without escaping the path, so from
       `~/Library/Application Support` no video opened. `rc_player.m`, in the
       game library, escapes those URLs inside the process.
     - On the built-in screen of a MacBook with a notch the game stayed black
       after the intro. It keeps only the 16:10, 16:9 and 21:9 entries of
       `Screen.resolutions` (`GameSettings.ScanResolutions`) and reads the
       first ratio left without checking that there is one. Unity's Mac
       player listed the modes whose pixels fit the screen's size in points;
       on such a screen that left the screen itself (1728x1117), and the
       startup routine died on an `IndexOutOfRangeException`. The runtime
       adds the largest 16:10 resolution that fits (1728x1080)
       (`rc_resolution_list` in `rc_il2cpp.cpp`, `rc_resolution.h`).
     - **Retina resolutions.** PlayerSettings in a Windows build has
       `macRetinaSupport` off: the player then counts the screen in points,
       and macOS scales the picture up. `convert_assets.py` turns it on, and
       the list goes up to the panel's native resolution (3456x2160). Native
       is a choice, not the default: an M1 Pro draws the menu at 13 frames a
       second there and at 44 at 1728x1080. Three things had to be put right
       for that (`rc_screen_resolutions` in `rc_il2cpp.cpp`):
       - In fullscreen, Unity's Mac player starts at the screen's own
         resolution whatever it stored, and the game doesn't set the one in
         its settings, since on Windows the player starts at it. The runtime
         sets it when the game first reads the list, after the intro; with
         none in the settings, the screen's size in points.
       - The player can drop that request (seen in two runs; the likely cause
         is a window resize reported before it is carried out), so it is
         checked and repeated.
       - A choice that isn't confirmed is taken back by setting the one in the
         settings or, with none there, the current one: the choice itself. So
         the starting resolution is put in the settings.
     The menu's 3D scene first came up unlit, then (once lit) overexposed
     and yellow. Two faults, neither in the scene data:
     - **Stencil channel.** HDRP reads the stencil buffer through
       `_StencilTexture` with Core RP's `GetStencilValue`, which takes `.y`
       on D3D11 (the G8 of X24_G8_UINT) and `.x` everywhere else. Programs
       translated from D3D11 bytecode read `.y`, which a Metal stencil view
       returns as 0, so no pixel was marked for deferred lighting (nor for
       SSR, TAA, decals). `metal_shaders.py` reads every `_StencilTexture`
       component from the first channel (474 reads in 433 programs).
     - **Generic field layout.** The runtime computes the field offsets of
       generic instances itself, by the C++ ABI it was built for: with clang
       a derived class's first field may sit in its base's tail padding
       (`VolumeParameter<Vector4>.m_Value` at 0x14), with MSVC it starts at
       the base's aligned size (0x18), where the Windows-compiled game code
       reads it. Unity's deserializer wrote volume settings through the
       runtime's offsets, so every Vector2/Vector4/Color volume parameter was
       read one float late: lift/gamma/gain lost blue (gamma blue 4.0, gain
       blue 0.33: the yellow tint), and the auto exposure's ranges were
       wrong. Objects of such classes were also allocated short.
       `build_bridge_native.sh` rebuilds the lump holding `FieldLayout.cpp`
       with a copy that takes its `IL2CPP_CXX_ABI_MSVC` branch, and
       `boot_game --check-layout` checks the result (0x18).
     - (The missing scripts Unity reports, `!ftraceLightmaps` among them, are
       null in the shipped data: the Windows build reports them too.)
     The menu now renders with the game's own lighting, exposure and colour
     grading. Found with a new debugging aid: `RC_TRACE_ICALLS=part,...`
     logs each call of the matching internal calls with its arguments
     (vectors, colours and strings decoded) and result; `!part` marks a
     static method. Not checked yet: whether sound is heard, and the game
     past the menu.
     Open question: in the menu the depth of field's near layer (the table
     edge, the chair arm, Kate's hands, nearer than the autofocus distance)
     ends in hard, tile-like edges. Not motion blur (same with it off in the
     game's settings), and not the tile classification (putting every tile
     in both near and far lists changes nothing). Possibly how HDRP's
     non-physical gather looks; no Windows reference to compare with yet.
     One run of three before FMOD also crashed in an interface call in
     `VolumeComponent.FindParameters` (HDRP volume set-up). The guest stacks
     and registers were not GC roots, so objects only translated code held
     could be collected: the runtime now registers each guest thread's live
     stack and its registers with Boehm (`GC_set_push_other_roots`, chaining
     the previous hook; `recomp/tests/gc_roots_test.c`). Not seen since.
     Rerunning `bind_runtime.py` then lost 47 of 1,469 bindings (among
     them `GenericMethod::GetMethod`, whose translated copy calls the
     unimplemented `AcquireSRWLockShared`), and the build kept the older
     map. The binder is deterministic; what changed was `Program.walk`,
     which since the chained-chunk fix stops where a function falls through
     into its next .pdata chunk. That is right for translation, but the
     binder's neighbourhood pass compares whole functions' call sequences,
     so it now walks through the chunks (`walk_through_chunks`): the map
     again has every binding the tested one had. Found by the first clean
     install (`tools/install.sh`),
     which also binds a second time once the build has dumped the internal
     calls and named the C runtime's math functions, since both anchor the
     binding and don't exist yet on its first run.
     zlib and brotli are never bound (`FOREIGN_LAYOUT_SOURCES`, the
     functions of their compile units in the probe's dSYM): zlib's
     `z_stream` has `unsigned long` fields, 4 bytes on Windows and 8 on
     macOS, so a native `inflate` would read a Windows stream's pointers
     from the wrong offsets. The tested build had 16 brotli functions bound
     (unused so far); the clean install's walk also found 7 zlib ones.
   - a host-to-guest call (`rc_call_guest`, `rc_invoke`) restores the guest's
     callee-saved registers (rbx, rbp, rsi, rdi, r12-r15, xmm6-15) as well as
     rsp when it ends. A guest callee restores them itself on return, but not
     when a C++ exception unwinds its frames. Unity catches managed exceptions
     thrown from `Awake`/`OnEnable`/`Update` and carries on, so the guest
     caller resumed with registers the unwound frames had changed. The first
     case found: `Object.Instantiate` came back with `rdi`, the shared generic
     method's `MethodInfo*`, pointing into the stack. The EH harness checks
     this.
   - P/Invoke resolution goes through host code (`rc_codegen_resolve_pinvoke`
     in `rc_il2cpp.cpp`). The Windows `PInvokeArguments` holds the module name
     as UTF-16 (`Il2CppNativeChar` is `wchar_t` there), and the native runtime
     read it as UTF-8 (the DLL "B").
   - Windows system P/Invokes run host shims (`runtime/rc_pinvoke.c`).
     The game code links these (found by scanning both code sections for
     calls to the two resolvers and the literals before them):
     - bcrypt `BCryptGenRandom`;
     - kernel32: files and directories, find handles, full paths, console,
       time zone, `FormatMessageW`, `MultiByteToWideChar`, `LoadLibraryExW`;
     - ntdll `NtCreateFile`/`NtQueryDirectoryFile` (directory enumeration);
     - advapi32 registry calls (an empty registry), user32 `LoadStringW`,
       iphlpapi `GetNetworkParams`.

     The rules:
     - `rc_pinvoke_system` gives a system function a host stub
       (`rc_host_stub`) that runs the shim with the guest's registers:
       Windows x64 arguments, UTF-16 strings, Windows structures.
     - A system function with no shim fails with
       `ERROR_CALL_NOT_IMPLEMENTED`, logged under `RC_VERBOSE`.
     - Paths lose `\\?\`, `\??\` and drive prefixes, and `\` becomes `/`.
     - The last error goes through `errno`, which the native
       `il2cpp_codegen_marshal_store_last_error` reads on POSIX.
     - Files, directories and searches are kept in a small handle table.
     - Time zone rules come from the C library's zone (DST transitions
       found by search, written as Windows rules).
     - `recomp/tests/pinvoke_test.c` checks them against Windows behaviour.
   - The game ships its plugins as Windows DLLs (FMOD Studio for audio, GOG
     Galaxy, Xbox GDK, Resonance Audio, Meta XR Audio). FMOD Studio goes to
     its Mac build when you provide it (stage 6). The others still resolve
     natively and fail with `DllNotFoundException`.
   - debugging aid: `boot_game <GameAssembly.dll> <Game_Data> --methods
     <out.tsv>` writes every method's address (the `F_<address>` names in
     translated code and crash reports) and its managed name.
   - debugging aid: `RC_CHECK_STACK=1 recomp/build_game.sh` (and
     `recomp/tests/run.sh`) builds translated code that checks, after every
     translated `call`, that rsp is back where it was. It then names the call
     site and the callee: `call at X to Y returned with rsp off by N`.
     The check sits at call sites, not at `ret`: cold fragments that a
     parent tail-jumps into return the parent's frame. Its objects go to a
     separate directory (`obj-O2-check`).

Test plan: run a Windows IL2CPP build of a small test project through the same
translator first, then compare its behaviour with the native Mac build of that
project. Only then try the game.

### 5. Shaders

The game ships 193 `Shader` and 118 `ComputeShader` objects with D3D11
programs only (shader compiler platform 4). The Mac player wants platform 14,
whose programs are Metal Shading Language source that it compiles at load
time (`newLibraryWithSource`). `tools/shaders/convert.sh` converts them at
setup into `<work>/shaders`, and `make_app.sh` links those files in place of
the originals.

- [x] Read and write the serialized shaders (`unity_blob.py`): the
      per-platform LZ4 blob, its entry table, and the two entry kinds.
  - A **program entry** holds: version 202012090, GPU program type, four
    statistics words, keywords, code, and the vertex channel bindings.
  - A **parameter entry** holds: constant buffers with members and structs,
    then texture/cbuffer/buffer/inline-sampler bindings, all with inline
    names.
  - All 6,521 D3D11 parameter tables and 20,844 programs we tried
    re-encode to the same bytes.
  - Unity's Metal program layout comes from the copies of Unity's built-in
    shaders that carry both D3D11 and Metal (the Windows `unity default
    resources`), plus the Editor's and Mac player's resources:
    - graphics programs: a 48-byte header (`0xf00dcafe`) then `xlatMtlMain`
      and the source;
    - compute kernels: a 20-byte header (`0xdeadcafe`, thread group size) then
      `computeMain`.
- [x] DXBC → MSL with Unity's own open-source cross-compiler, HLSLcc (MIT,
      pinned revision; `build_hlslcc.sh`), and our driver `hlslcc_tool.cpp`.
      It prints the translation and HLSLcc's reflection callbacks as JSON.
  - Unity strips the reflection chunk (RDEF) from the DXBC it stores, and
    HLSLcc crashes without it. `dxbc.py` builds one from two sources:
    - the program's own declarations (`dcl_resource`, samplers, UAVs,
      strides);
    - Unity's parameter table (names, constant buffer layouts).
  - Details:
    - samplers take the name of the texture that uses them;
    - Unity's inline sampler states become names HLSLcc parses back into
      `constexpr sampler`s;
    - structured buffers get the "resource bind info" entry HLSLcc reads
      their stride from;
    - UAVs whose hidden counter the code uses (`imm_atomic_alloc`/`consume`;
      fxc doesn't flag them in the declaration) get the append/consume type.
  - Our HLSLcc fix (`hlslcc-patches/0001`): reading multisampled texture
    arrays, plus `ivec2` (GLSL) offsets in Metal reads.
- [x] Keep the D3D11 constant buffer layout (`metal_shaders.Layout`).
  - HLSLcc packs Metal structs naturally. But Unity fills its built-in
    buffers (`UnityPerDraw`, `UnityPerFrame`...) with fixed layouts, and
    HDRP uploads whole C# structs laid out as HLSL cbuffers.
  - So each struct is rebuilt at the D3D11 offsets, using:
    - `uchar` padding for gaps;
    - `packed_float3`/`packed_float2` where HLSL packs a member into the
      spare lanes;
    - float/float2 arrays widened to `float4` (one register per element),
      with their uses patched to `.x`/`.xy`.
  - The Metal parameter tables then keep the D3D11 offsets. Unity's own
    Metal tables do the same for the built-in buffers.
- [x] Unity's Metal conventions where public HLSLcc differs:
  - render target remapping through function constant 1
    (`rp_output_remap_mask`);
  - `invariant` vertex positions;
  - vertex channels bound by input semantic, as target 13 + attribute.
- [x] Bindings from HLSLcc's reflection:
  - Metal slots are allocated in order;
  - fragment and compute UAVs keep their register numbers, as in Unity;
  - a counter's slot is in the binding's high 16 bits, as in Unity's Metal
    data.
- [x] Compute shaders get a Metal variant (renderer 16) next to the D3D11
      and D3D12 ones, kernel by kernel.
- [x] HLSLcc results are cached by input in SQLite. `--validate` compiles
      every distinct Metal program with the Metal framework
      (`metal_check.m`).
- [x] BuildSettings in `globalgamemanagers` lists Metal (16) as the only
      graphics API, in place of D3D12 and D3D11. `SelectRenderingApi` picks
      the window's renderer from that list, so with Direct3D only the
      window's view gets no `CAMetalLayer`.
- [x] Tessellation (the tree trunks' `BotD_Graph_Lit_Tessellation` and the
      river's `SG_WaterRiver01`, 394 programs in `sharedassets6`). Unity's
      Metal player runs a tessellated pass from one vertex program whose
      library holds both a compute kernel named `patchKernel` (vertex + hull
      shader, writing control points and tessellation factors) and a
      `[[patch]]` vertex function `xlatMtlMain` (the domain shader); it reads
      the partition mode, winding, maximum factor, patches per thread group
      and the number of buffer slots before the kernel's own buffers from the
      program header, and draws with `drawPatches`. HLSLcc makes exactly those
      pieces when the three stages are translated in order with
      `HLSLCC_FLAG_METAL_TESSELLATION` and one `GLSLCrossDependencyData`
      (`hlslcc_tool -c`); the sources are concatenated (`TessJob`,
      `finish_tess`). Each stage keeps only the keywords it uses, so a vertex
      variant pairs with every hull and domain variant that agrees with it on
      the keywords both know (`_tess_combos`; the domain alone knows
      `_TESSELLATION_PHONG`), and each pairing becomes a vertex subprogram with
      the union of the keywords. The pass loses its hull and domain programs
      and their `m_ProgramMask` bits. Before this the passes were dropped and
      Unity drew the trees and the river with its magenta error shader.
- [ ] Not converted:
  - passes with a geometry stage, as a whole (Metal has no geometry stage).
    Their vertex shaders feed the next stage and have no clip-space
    position, so they can't be kept alone. Unity then finds the subshader
    unsupported and falls back (none in this game);
  - a float array with a scalar packed into its last register (the Graphy
    FPS overlay);
  - one compute kernel using texture atomics.
- [x] The whole game: 529,527 programs and kernels in 26 data files; 7 not
      converted (below), 3 dropped in geometry passes (`unity_builtin_extra`,
      never drawn). Before tessellation was converted, all 13,200 distinct
      Metal sources compiled with the Metal framework; since then the 95
      combined tessellation programs and all 1,468 distinct programs of
      `sharedassets6` (the file that holds both tessellated shaders) do too.
- [ ] HLSLcc is slow on large HDRP programs: about 0.2 s each, in
      `PruneTempRegisters`. The first full conversion takes a while; the
      cache makes reruns quick.

### 6. Assets and plugins

- [ ] Patch the serialized files' target platform (StandaloneWindows64 →
      StandaloneOSX), working on copies or overlays in the work directory
- [ ] Check texture formats: BC1–7 are supported on Apple Silicon Metal
- [x] FMOD Studio for macOS, same version, downloaded by you from fmod.com
      and taken by `tools/setup_fmod.sh` (version check, arm64 slices, into
      `<work>/plugins`). The game's 1,951 [DllImport] methods are dumped with
      their marshaled native signatures (`boot_game --pinvokes`), and
      `recomp/pinvokes.py` generates a typed guest → host thunk per shape
      (219 thunks, the icall generator reused). The runtime resolves a
      non-system module to `lib<module>.dylib` beside the game library, and
      `dlsym` plus the thunk becomes a host stub. Delegate parameters
      (FMOD's event, debug, file and DSP callbacks, 141 in all) are passed as
      host trampolines into the guest function. Three functions whose
      callbacks take floats or more than six arguments are left out (custom
      3D rolloff and command replay), so they throw instead of being called
      wrongly. Callbacks inside a structure are bridged too, by a copy with
      the fields swapped for trampolines (`s_fmod_callback_struct`, FMOD's
      C layouts, the same on both platforms): `DSP_DESCRIPTION`
      (`createDSP`, `registerDSP`), `CREATESOUNDEXINFO` (`createSound`,
      `createStream`) and `STUDIO_BANK_INFO` (`loadBankCustom`). The game's
      lip sync creates a capture DSP whose `read` callback FMOD's mixer
      thread called at the x86-64 address in the image (a crash at Kate's
      first spoken line); the callback in turn calls FMOD's
      `DSP_STATE.functions` (`getuserdata` and the like), native pointers
      that translated code now calls directly when they are in an FMOD
      library (integer and pointer arguments only). Tested with a stand-in plugin (`recomp/tests/plugin_lib.c`):
      floats in xmm and on the stack, an 8-byte struct by value, a callback,
      a float return. Run against the real FMOD 2.02.21: all 583 FMOD
      entry points the game declares are exported by the two libraries,
      and the audio module starts. `System::loadPlugin` is intercepted
      (stage 6 status above); FMOD's `resonanceaudio.dylib` is in the
      download but the game's settings don't load it.
- [ ] Rebuild Resonance Audio for arm64; stub Galaxy and the Xbox GDK DLLs
- [ ] Find out what `AudioPluginAxelF` and `MetaXRAudioFMOD` do on Mac

### 7. App

- [x] Put together the app in the work directory: Mac player,
      `GameAssembly.dylib`, data (linked, not copied), signed ad hoc
      (`tools/make_app.sh`)
- [ ] Plugins (stage 6), an icon, and Metal by default once the shaders are
      converted

## Effort and risk

Stages 1–2 are done. Stage 4 (above all exceptions and the ABI bridge) and
stage 5 (shader binding conventions) are each research-sized jobs: think
months of focused work, not days. Static-recompilation projects of similar
size have taken small teams a year or more. The analysis shows this binary is
unusually friendly to translation (exact function boundaries, almost no OS
calls in the game code, no AVX), and that improves the odds a lot.

Interim option for playing now: run the Windows build through Wine with
Apple's D3DMetal (Game Porting Toolkit, CrossOver, or Whisky-style wrappers).
Graphics run on Metal, but the CPU code runs under Rosetta 2, so it isn't native.
