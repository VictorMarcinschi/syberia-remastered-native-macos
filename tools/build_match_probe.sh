#!/usr/bin/env bash
# Build a larger IL2CPP probe for recomp/bind_runtime.py: Unity's IL2CPP run
# (macOS arm64, with the game's settings) over every assembly that the game
# uses AND that ships with the user's Unity install (mscorlib, System*,
# UnityEngine modules). More shared methods means more votes when naming the
# runtime functions the game's code calls. Output: <work>/il2cpp-match.
#
#   tools/build_match_probe.sh [--clean]
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }

[[ -f "$REPO/.work.conf" ]] || die "run ./setup.sh first"
source "$REPO/.work.conf"; WORK="${SYBERIA_WORK:?}"
[[ -f "$WORK/unity.env" ]] || die "run tools/find_unity.sh first"
source "$WORK/unity.env"

OUT="$WORK/il2cpp-match"
[[ "${1:-}" == "--clean" ]] && rm -rf "$OUT"
mkdir -p "$OUT/asm"

DOTNET="$UNITY_APP/Contents/NetCoreRuntime/dotnet"
AOT="$UNITY_APP/Contents/MonoBleedingEdge/lib/mono/unityaot-macos"
MSS="$UNITY_APP/Contents/PlaybackEngines/MacStandaloneSupport"
ENGINE="$MSS/Variations/il2cpp/Managed"

info "selecting assemblies the game and Unity have in common"
"$REPO/.venv/bin/python" -I "$REPO/recomp/bind_runtime.py" --list-common "$AOT" "$ENGINE" > "$OUT/common.txt"
n=0
while IFS= read -r name; do
  for d in "$AOT" "$AOT/Facades" "$ENGINE"; do
    if [[ -f "$d/$name" ]]; then cp "$d/$name" "$OUT/asm/"; n=$((n+1)); break; fi
  done
done < "$OUT/common.txt"
# references the selected assemblies may need
for ref in netstandard.dll; do
  [[ -f "$OUT/asm/$ref" ]] || { [[ -f "$AOT/Facades/$ref" ]] && cp "$AOT/Facades/$ref" "$OUT/asm/"; }
done
info "$n assemblies selected"

GAME_OPTS=(--emit-null-checks --enable-array-bounds-check)
SLICE=$(sed -n 's/^gc-max-time-slice=\([0-9][0-9]*\).*/\1/p' "$WORK/game/SyberiaHD_Data/boot.config" 2>/dev/null | head -1)
[[ -n "$SLICE" && "$SLICE" != 0 ]] && GAME_OPTS+=(--incremental-g-c-time-slice="$SLICE")

info "running Unity IL2CPP over them (a few minutes)"
run_il2cpp() {
  "$DOTNET" "$IL2CPP_DIR/build/deploy/il2cpp.dll" \
      --convert-to-cpp --compile-cpp \
      --platform=MacOSX --architecture=ARM64 --configuration=Release \
      --libil2cpp-static --baselib-directory="$MSS" "${GAME_OPTS[@]}" \
      --dotnetprofile=unityaot-macos \
      --directory="$OUT/asm" --generatedcppdir="$OUT/gen" --cachedirectory="$OUT/cache" \
      --data-folder="$OUT/data" --outputpath="$OUT/GameAssembly.dylib" \
      > "$OUT/build.log" 2>&1
}
# IL2CPP must resolve every reference up front; copy missing ones from the
# Unity install and retry (UnityEngine.dll alone references every module).
for attempt in $(seq 1 40); do
  if run_il2cpp; then break; fi
  missing=$(sed -n 's/.*MissingAssemblyException: \([A-Za-z0-9_.]*\) was not resolved up front.*/\1/p' "$OUT/build.log" | head -1)
  [[ -n "$missing" ]] || { grep -E "error|Error" "$OUT/build.log" | head -20 >&2; die "IL2CPP build failed; full log: $OUT/build.log"; }
  found=""
  for d in "$ENGINE" "$AOT" "$AOT/Facades"; do
    [[ -f "$d/$missing.dll" ]] && { cp "$d/$missing.dll" "$OUT/asm/"; found=1; break; }
  done
  [[ -n "$found" ]] || die "reference $missing is not in the Unity install"
  echo "    added reference: $missing"
done
[[ -f "$OUT/GameAssembly.dylib" ]] || die "IL2CPP build did not finish; full log: $OUT/build.log"
# bind_runtime.py reads the names of the zlib and brotli functions from it
info "linking debug info (dsymutil)"
rm -rf "$OUT/GameAssembly.dylib.dSYM"
xcrun dsymutil "$OUT/GameAssembly.dylib" -o "$OUT/GameAssembly.dylib.dSYM"
info "built $OUT/GameAssembly.dylib ($(du -h "$OUT/GameAssembly.dylib" | cut -f1))"
