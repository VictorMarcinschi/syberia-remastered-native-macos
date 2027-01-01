#!/usr/bin/env bash
# Translate the user's GameAssembly.dll (x86-64) to C and build it for arm64.
# Everything is written to <work>/recomp; nothing derived from the game is
# ever written inside this repository.
#
#   recomp/build_game.sh [--retranslate] [-O1|-O2]
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }

RETRANSLATE=0; OPT=-O2
for a in "$@"; do
  case "$a" in
    --retranslate) RETRANSLATE=1 ;;
    -O0|-O1|-O2|-O3|-Os) OPT="$a" ;;
    *) die "unknown argument: $a" ;;
  esac
done

[[ -f "$REPO/.work.conf" ]] || die "run ./setup.sh first"
source "$REPO/.work.conf"
WORK="${SYBERIA_WORK:?}"
DLL="$WORK/game/GameAssembly.dll"
[[ -f "$DLL" ]] || die "game not prepared: $DLL"
[[ -x "$REPO/.venv/bin/python" ]] || die "python env missing: python3 -m venv .venv && .venv/bin/pip install iced-x86"

OUT="$WORK/recomp"
GEN="$OUT/gen"
OBJ="$OUT/obj$OPT"
# RC_CHECK_STACK=1: translated functions check rsp at every ret (debugging;
# see recomp.h). Its objects are kept apart from the normal ones.
CHECK_FLAGS=""
if [[ -n "${RC_CHECK_STACK:-}" ]]; then CHECK_FLAGS="-DRC_CHECK_STACK"; OBJ="$OBJ-check"; fi
mkdir -p "$OUT"

if [[ $RETRANSLATE -eq 1 || ! -f "$GEN/table.c" ]]; then
  info "translating x86-64 -> C (about 90 s)"
  rm -rf "$GEN.new"
  BRIDGE=()
  # runtime functions replaced by thunks into the native libil2cpp (recomp/bridge.py)
  [[ -f "$WORK/bind/bridge.json" ]] && BRIDGE=(--bridge "$WORK/bind/bridge.json")
  "$REPO/.venv/bin/python" -I "$REPO/recomp/x64recomp.py" "$DLL" --out "$GEN.new" --section il2cpp "${BRIDGE[@]}" \
    | tee "$OUT/translate.log"
  # keep files that came out the same, so their objects stay up to date
  mkdir -p "$GEN"
  for f in "$GEN"/*; do [[ -e "$f" && ! -e "$GEN.new/$(basename "$f")" ]] && rm -f "$f"; done
  changed=0
  for f in "$GEN.new"/*; do
    b="$(basename "$f")"
    if cmp -s "$f" "$GEN/$b"; then rm -f "$f"; else mv -f "$f" "$GEN/$b"; changed=$((changed + 1)); fi
  done
  rm -rf "$GEN.new"
  info "$changed generated files changed"
fi

info "compiling $(ls "$GEN"/*.c "$GEN"/*.cpp | wc -l | tr -d ' ') files for arm64 ($OPT, $(sysctl -n hw.ncpu) jobs)"
mkdir -p "$OBJ"
# The runtime headers go through CPATH so paths with spaces need no quoting.
export CPATH="$REPO/recomp/runtime"
# Unwind tables everywhere: C++ exceptions pass through translated C frames.
export CFLAGS_GEN="$OPT -w -ffp-contract=off -fwrapv -fno-strict-aliasing -fPIC -funwind-tables $CHECK_FLAGS"
compile_one() {
  local src="$1" base; base="$(basename "$1")"; local obj="$2/${base%.*}.o"
  [[ "$obj" -nt "$src" ]] && return 0
  # functions with C++ EH tables are emitted as C++ (eh_*.cpp)
  # shellcheck disable=SC2086  # CFLAGS_GEN is a plain flag list
  case "$src" in
    *.cpp) clang++ -std=gnu++17 $CFLAGS_GEN -c "$src" -o "$obj" ;;
    *)     clang $CFLAGS_GEN -c "$src" -o "$obj" ;;
  esac || { echo "failed: $src" >&2; return 1; }
}
export -f compile_one
# stale objects from an earlier translation would be linked in
for o in "$OBJ"/*.o; do
  [[ -e "$o" ]] || continue
  b="$(basename "$o" .o)"; [[ -f "$GEN/$b.c" || -f "$GEN/$b.cpp" ]] || rm -f "$o"
done
find "$GEN" \( -name '*.c' -o -name '*.cpp' \) -print0 | \
  xargs -0 -P "$(sysctl -n hw.ncpu)" -n 1 -I{} bash -c 'compile_one "$1" "$2"' _ {} "$OBJ" || true
info "checking objects"
n_src=$(ls "$GEN"/*.c "$GEN"/*.cpp | wc -l | tr -d ' '); n_obj=$(ls "$OBJ"/*.o 2>/dev/null | wc -l | tr -d ' ')
[[ "$n_src" == "$n_obj" ]] || die "only $n_obj of $n_src files compiled"

info "linking libgame_recomp.dylib"
# shellcheck disable=SC2086
clang $CFLAGS_GEN -fexceptions -c "$REPO/recomp/runtime/rc_runtime.c" -o "$OUT/rc_runtime.o"
# shellcheck disable=SC2086
clang++ -std=gnu++17 $CFLAGS_GEN -c "$REPO/recomp/runtime/rc_eh.cpp" -o "$OUT/rc_eh.o"
# shellcheck disable=SC2086
clang $CFLAGS_GEN -fexceptions -c "$REPO/recomp/runtime/rc_tramp.c" -o "$OUT/rc_tramp.o"
# shellcheck disable=SC2086
clang $CFLAGS_GEN -fexceptions -c "$REPO/recomp/runtime/rc_pinvoke.c" -o "$OUT/rc_pinvoke.o"
# shellcheck disable=SC2086
clang $CFLAGS_GEN -c "$REPO/recomp/runtime/rc_player.m" -o "$OUT/rc_player.o"
NATIVE=()
ICALLS=()
if grep -q "^  bridge:" "$OUT/translate.log" 2>/dev/null; then
  # bridge thunks call the native runtime (tools/build_bridge_native.sh)
  [[ -f "$WORK/native/libil2cpp_rt.a" ]] || die "bridge thunks need tools/build_bridge_native.sh"
  # the whole runtime goes in: the il2cpp_* API is what UnityPlayer calls
  NATIVE=("$WORK/native/rc_inline.o" "$WORK/native/rc_il2cpp.o" -Wl,-force_load,"$WORK/native/libil2cpp_rt.a"
          -framework Foundation -framework CoreFoundation -framework Security -framework SystemConfiguration -lz)
  # icall thunks (recomp/icalls.py); an empty table until the signatures are dumped
  [[ -f "$WORK/native/rc_icalls.c" ]] || "$REPO/.venv/bin/python" -I "$REPO/recomp/icalls.py" > /dev/null
  # shellcheck disable=SC2086
  clang $CFLAGS_GEN -c "$WORK/native/rc_icalls.c" -o "$OUT/rc_icalls.o"
  # P/Invoke thunks for plugins with a Mac build (recomp/pinvokes.py, from boot_game --pinvokes)
  [[ -f "$WORK/native/rc_pinvokes.c" ]] || "$REPO/.venv/bin/python" -I "$REPO/recomp/pinvokes.py" > /dev/null
  # shellcheck disable=SC2086
  clang $CFLAGS_GEN -Wno-unused-function -c "$WORK/native/rc_pinvokes.c" -o "$OUT/rc_pinvokes.o"
  ICALLS=("$OUT/rc_icalls.o" "$OUT/rc_pinvokes.o")
fi
link() {
  clang++ -dynamiclib -o "$OUT/libgame_recomp.dylib" "$OBJ"/*.o "$OUT/rc_runtime.o" "$OUT/rc_eh.o" "$OUT/rc_tramp.o" "$OUT/rc_pinvoke.o" "$OUT/rc_player.o" \
    "${ICALLS[@]}" "${NATIVE[@]}" -framework Foundation -framework CoreGraphics -install_name @rpath/libgame_recomp.dylib
}
link
if [[ ${#ICALLS[@]} -gt 0 ]]; then
  # boot probe: starts the native runtime on the game's metadata (recomp/tests/boot_game.c)
  clang -O1 -I"$REPO/recomp/runtime" "$REPO/recomp/tests/boot_game.c" -L"$OUT" -lgame_recomp \
    -Wl,-rpath,"$OUT" -o "$OUT/boot_game"
  if [[ ! -s "$WORK/bind/icalls.jsonl" || "$DLL" -nt "$WORK/bind/icalls.jsonl" ]]; then
    info "dumping internal call signatures from the game's metadata"
    "$OUT/boot_game" "$DLL" "$WORK/game/$(basename "$(ls -d "$WORK"/game/*_Data | head -1)")" \
      --icalls "$WORK/bind/icalls.jsonl" | tail -1
    "$REPO/.venv/bin/python" -I "$REPO/recomp/icalls.py" | tail -1
    # shellcheck disable=SC2086
    clang $CFLAGS_GEN -c "$WORK/native/rc_icalls.c" -o "$OUT/rc_icalls.o"
    link
    # the dump also binds the runtime's own internal calls (recomp/icall_bind.py):
    # with new bindings, translate again (only changed files recompile)
    cp "$WORK/bind/bridge.json" "$OUT/bridge.before.json"
    "$REPO/.venv/bin/python" -I "$REPO/recomp/bridge.py" | head -1
    if ! cmp -s "$WORK/bind/bridge.json" "$OUT/bridge.before.json"; then
      info "internal call bindings changed: translating again"
      exec "$0" --retranslate "$OPT"
    fi
  fi
  # P/Invoke signatures (plugins such as FMOD): the thunks for those with a Mac
  # build come from them (recomp/pinvokes.py)
  if [[ ! -s "$WORK/bind/pinvokes.jsonl" || "$DLL" -nt "$WORK/bind/pinvokes.jsonl" ]]; then
    info "dumping P/Invoke signatures from the game's metadata"
    "$OUT/boot_game" "$DLL" "$WORK/game/$(basename "$(ls -d "$WORK"/game/*_Data | head -1)")" \
      --pinvokes "$WORK/bind/pinvokes.jsonl" | tail -1
    "$REPO/.venv/bin/python" -I "$REPO/recomp/pinvokes.py" | tail -1
    # shellcheck disable=SC2086
    clang $CFLAGS_GEN -Wno-unused-function -c "$WORK/native/rc_pinvokes.c" -o "$OUT/rc_pinvokes.o"
    link
  fi
  # the C runtime's math functions, named by running them (recomp/crt_bind.py);
  # again whenever the runtime map changes what is left unbound
  if [[ ! -s "$WORK/bind/crt_map.json" || "$WORK/bind/runtime_map.json" -nt "$WORK/bind/crt_map.json" ]]; then
    info "naming the C runtime's math functions by what they compute"
    "$REPO/.venv/bin/python" -I "$REPO/recomp/crt_bind.py" | sed -n 2p
    cp "$WORK/bind/bridge.json" "$OUT/bridge.before.json"
    "$REPO/.venv/bin/python" -I "$REPO/recomp/bridge.py" | head -1
    if ! cmp -s "$WORK/bind/bridge.json" "$OUT/bridge.before.json"; then
      info "C runtime bindings changed: translating again"
      exec "$0" --retranslate "$OPT"
    fi
  fi
fi
file "$OUT/libgame_recomp.dylib"
info "built $OUT/libgame_recomp.dylib ($(du -h "$OUT/libgame_recomp.dylib" | cut -f1))"
