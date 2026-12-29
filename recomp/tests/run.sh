#!/usr/bin/env bash
# Differential test of the translator. Builds tests/cases.c as a Windows x64
# DLL, translates it, builds the result for arm64, and compares every case
# with the same C compiled natively. Uses only our own test code.
#   recomp/tests/run.sh [-O0|-O2] [extra clang flags for the Windows build]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OPT="${1:--O2}"; shift || true
B="${TMPDIR:-/tmp}/syberia-recomp-tests"
rm -rf "$B"; mkdir -p "$B/gen"
LLD=/opt/homebrew/opt/lld/bin/lld-link
[[ -x "$LLD" ]] || { echo "needs lld-link: brew install lld"; exit 1; }
COMMON=(-fwrapv -ffp-contract=off -fno-strict-aliasing)
[[ -n "${RC_CHECK_STACK:-}" ]] && COMMON+=(-DRC_CHECK_STACK)   # rsp checked at every translated ret

echo "==> Windows x64 DLL ($OPT $*)"
clang --target=x86_64-pc-windows-msvc "$OPT" "${COMMON[@]}" -fno-stack-protector -mno-stack-arg-probe "$@" \
  -c "$HERE/cases.c" -o "$B/cases.obj"
"$LLD" /dll /noentry /nodefaultlib /out:"$B/cases.dll" "$B/cases.obj" >/dev/null

echo "==> translate"
"$REPO/.venv/bin/python" -I "$REPO/recomp/x64recomp.py" "$B/cases.dll" --out "$B/gen"

echo "==> build for arm64"
RT="$REPO/recomp/runtime"
(cd "$B" && clang -O2 "${COMMON[@]}" -funwind-tables -w -I"$RT" -c gen/*.c)
clang -O2 "${COMMON[@]}" -c "$HERE/cases.c" -o "$B/native_cases.o"
clang -O2 "${COMMON[@]}" -fexceptions -I"$RT" -c "$RT/rc_runtime.c" -o "$B/rc_runtime.o"
clang++ -O2 -std=gnu++17 "${COMMON[@]}" -I"$RT" -c "$RT/rc_eh.cpp" -o "$B/rc_eh.o"
clang -O2 "${COMMON[@]}" -fexceptions -w -I"$RT" -c "$RT/rc_tramp.c" -o "$B/rc_tramp.o"
clang -O2 "${COMMON[@]}" -I"$RT" -I"$HERE" -c "$HERE/harness.c" -o "$B/harness.o"
clang++ -o "$B/harness" "$B"/*.o

echo "==> run"
"$B/harness" "$B/cases.dll"

echo "==> screen resolutions"
clang++ -O2 -std=gnu++17 -I"$RT" "$HERE/resolution_test.cpp" -o "$B/resolution_test"
"$B/resolution_test"

# ---- C++ exceptions: MSVC EH tables and funclets -> host C++ exceptions -----
E="$B/eh"; mkdir -p "$E/gen" "$E/obj"
WIN=(--target=x86_64-pc-windows-msvc)
echo "==> EH: Windows x64 DLL ($OPT $*)"
# import libraries for the two DLLs the test imports from (stubs: the runtime
# binds host_raise; RaiseException is never reached)
printf 'void RaiseException(void){}\n' > "$E/k32.c"
printf 'void host_raise(void*a){}\n' > "$E/host.c"
for n in k32 host; do clang "${WIN[@]}" -c "$E/$n.c" -o "$E/$n.obj"; done
"$LLD" /dll /noentry /nodefaultlib /export:RaiseException /out:"$E/kernel32.dll" /implib:"$E/kernel32.lib" "$E/k32.obj" >/dev/null
"$LLD" /dll /noentry /nodefaultlib /export:host_raise /out:"$E/rchost.dll" /implib:"$E/rchost.lib" "$E/host.obj" >/dev/null
clang++ "${WIN[@]}" "$OPT" "${COMMON[@]}" -fexceptions -fcxx-exceptions -fno-stack-protector -mno-stack-arg-probe "$@" \
  -c "$HERE/eh_cases.cpp" -o "$E/eh_cases.obj"
clang "${WIN[@]}" -O2 -c "$HERE/eh_win_stubs.c" -o "$E/stubs.obj"
"$LLD" /dll /noentry /nodefaultlib /out:"$E/eh_cases.dll" "$E/eh_cases.obj" "$E/stubs.obj" "$E/kernel32.lib" "$E/rchost.lib" >/dev/null

echo "==> EH: translate"
"$REPO/.venv/bin/python" -I "$REPO/recomp/x64recomp.py" "$E/eh_cases.dll" --out "$E/gen"

echo "==> EH: build for arm64"
(cd "$E/obj" && clang -O2 "${COMMON[@]}" -funwind-tables -w -I"$RT" -c ../gen/*.c &&
  clang++ -O2 -std=gnu++17 "${COMMON[@]}" -w -I"$RT" -c ../gen/*.cpp)
clang++ -O2 -std=gnu++17 "${COMMON[@]}" -c "$HERE/eh_cases.cpp" -o "$E/obj/native_eh_cases.o"
clang++ -O2 -std=gnu++17 "${COMMON[@]}" -I"$RT" -c "$HERE/eh_harness.cpp" -o "$E/obj/eh_harness.o"
clang++ -o "$E/eh_harness" "$E"/obj/*.o "$B/rc_runtime.o" "$B/rc_eh.o" "$B/rc_tramp.o"

echo "==> EH: run"
"$E/eh_harness" "$E/eh_cases.dll"

echo "==> EH: FH4 continuation indexes"
clang++ -O2 -std=gnu++17 "${COMMON[@]}" -I"$RT" "$HERE/eh_fh4_test.cpp" "$B/rc_runtime.o" "$B/rc_eh.o" "$B/rc_tramp.o" -o "$E/eh_fh4_test"
"$E/eh_fh4_test"

# ---- ABI bridge: guest calls replaced by thunks into native code ------------
G="$B/bridge"; mkdir -p "$G/gen" "$G/obj"
echo "==> bridge: Windows x64 DLL ($OPT $*)"
clang "${WIN[@]}" "$OPT" "${COMMON[@]}" -fno-stack-protector -mno-stack-arg-probe "$@" -c "$HERE/bridge_cases.c" -o "$G/cases.obj"
clang "${WIN[@]}" "$OPT" "${COMMON[@]}" -fno-stack-protector -mno-stack-arg-probe "$@" -c "$HERE/bridge_callees.c" -o "$G/callees.obj"
clang "${WIN[@]}" "$OPT" "${COMMON[@]}" -fno-stack-protector -mno-stack-arg-probe "$@" -c "$HERE/icall_callees.c" -o "$G/icall_callees.obj"
"$LLD" /dll /noentry /nodefaultlib /out:"$G/bridge_cases.dll" "$G/cases.obj" "$G/callees.obj" "$G/icall_callees.obj" >/dev/null

echo "==> bridge: translate"
"$REPO/.venv/bin/python" -I "$REPO/recomp/x64recomp.py" "$G/bridge_cases.dll" --out "$G/gen" --bridge "$HERE/bridge_cases.json"

echo "==> bridge: build for arm64"
(cd "$G/obj" && clang -O2 "${COMMON[@]}" -funwind-tables -w -I"$RT" -c ../gen/*.c)
clang -O2 "${COMMON[@]}" -c "$HERE/bridge_cases.c" -o "$G/obj/native_cases.o"
clang -O2 "${COMMON[@]}" -c "$HERE/bridge_callees.c" -o "$G/obj/native_callees.o"
clang -O2 "${COMMON[@]}" -c "$HERE/icall_callees.c" -o "$G/obj/native_icall_callees.o"
# icall thunks from the test signatures, in the format boot_game --icalls writes
"$REPO/.venv/bin/python" -I "$REPO/recomp/icalls.py" --dump "$HERE/icall_cases.jsonl" --out "$G/rc_icalls.c" >/dev/null
clang -O2 "${COMMON[@]}" -Wall -Werror -I"$RT" -c "$G/rc_icalls.c" -o "$G/obj/rc_icalls.o"
clang -O2 "${COMMON[@]}" -I"$RT" -c "$HERE/bridge_harness.c" -o "$G/obj/bridge_harness.o"
clang++ -o "$G/bridge_harness" "$G"/obj/*.o "$B/rc_runtime.o" "$B/rc_eh.o" "$B/rc_tramp.o"

echo "==> bridge: run"
"$G/bridge_harness" "$G/bridge_cases.dll"

echo "==> guest stacks and registers as GC roots (runtime/rc_runtime.c)"
clang -O2 "${COMMON[@]}" -I"$RT" "$HERE/gc_roots_test.c" "$B/rc_runtime.o" "$B/rc_tramp.o" -lc++ -o "$B/gc_roots_test"
"$B/gc_roots_test"
echo "==> Windows system P/Invoke shims (runtime/rc_pinvoke.c)"
clang -O2 "${COMMON[@]}" -Wall -Werror -Wno-unused-parameter -I"$RT" -c "$RT/rc_pinvoke.c" -o "$B/rc_pinvoke.o"
# plugins with a Mac build: a stand-in plugin and thunks generated from its signatures
clang -O2 -dynamiclib "$HERE/plugin_lib.c" -o "$B/libtplug.dylib"
"$REPO/.venv/bin/python" -I "$REPO/recomp/pinvokes.py" --dump "$HERE/plugin_cases.jsonl" --out "$B/rc_pinvokes.c" >/dev/null
clang -O2 "${COMMON[@]}" -Wall -Werror -Wno-unused-function -I"$RT" -c "$B/rc_pinvokes.c" -o "$B/rc_pinvokes.o"
clang -O2 "${COMMON[@]}" -I"$RT" "$HERE/pinvoke_test.c" "$B/rc_runtime.o" "$B/rc_tramp.o" "$B/rc_pinvoke.o" \
  "$B/rc_pinvokes.o" -lc++ -o "$B/pinvoke_test"
RC_PLUGIN_DIR="$B" "$B/pinvoke_test"

echo "==> C runtime math matching (recomp/crt_bind.py)"
"$REPO/.venv/bin/python" -I "$HERE/crt_match_test.py"
