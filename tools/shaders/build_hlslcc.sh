#!/usr/bin/env bash
# Fetches and builds Unity's HLSLcc (MIT; github.com/Unity-Technologies/HLSLcc),
# the DX bytecode -> Metal cross-compiler Unity itself uses, plus our driver
# (tools/shaders/hlslcc_tool.cpp). Everything goes to the work folder; our
# changes to HLSLcc are the patches in tools/shaders/hlslcc-patches.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"; REPO="$(cd "$HERE/../.." && pwd)"
[[ -f "$REPO/.work.conf" ]] || { echo "run ./setup.sh first" >&2; exit 1; }
source "$REPO/.work.conf"; WORK="$SYBERIA_WORK"
SRC="$WORK/downloads/src/HLSLcc"; OUT="$WORK/tools/hlslcc"
REV=3ea1fcd   # pinned: the last public revision
if [[ ! -d "$SRC/.git" ]]; then
  git clone https://github.com/Unity-Technologies/HLSLcc.git "$SRC"
fi
git -C "$SRC" cat-file -e "$REV^{commit}" 2>/dev/null || git -C "$SRC" fetch -q
# the pinned revision plus our fixes (tools/shaders/hlslcc-patches, applied in order)
git -C "$SRC" checkout -q -f "$REV"
git -C "$SRC" reset -q --hard "$REV"
for p in "$HERE"/hlslcc-patches/*.patch; do
  git -C "$SRC" apply "$p"
done
mkdir -p "$OUT/obj"
INC=(-I"$SRC" -I"$SRC/include" -I"$SRC/src" -I"$SRC/src/internal_includes" -I"$SRC/src/cbstring")
pids=()
for f in "$SRC"/src/*.cpp "$SRC"/src/cbstring/*.c; do
  b="$(basename "$f")"; o="$OUT/obj/${b%.*}.o"
  [[ "$o" -nt "$f" ]] && continue
  case "$f" in
    *.c) clang -O2 -w "${INC[@]}" -c "$f" -o "$o" & ;;
    *)   clang++ -O2 -std=c++11 -w "${INC[@]}" -c "$f" -o "$o" & ;;
  esac
  pids+=($!)
done
for p in ${pids[@]+"${pids[@]}"}; do wait "$p"; done
rm -f "$OUT/libhlslcc.a"; ar rcs "$OUT/libhlslcc.a" "$OUT"/obj/*.o
clang++ -O2 -std=c++17 "${INC[@]}" "$HERE/hlslcc_tool.cpp" "$OUT/libhlslcc.a" -o "$OUT/hlslcc_tool"
# compiles Metal source the way the player does (MTLDevice newLibraryWithSource)
clang -O2 -fobjc-arc "$HERE/metal_check.m" -framework Metal -framework Foundation -o "$OUT/metal_check"
echo "built $OUT/hlslcc_tool, $OUT/metal_check"
