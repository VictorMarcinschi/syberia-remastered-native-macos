#!/usr/bin/env bash
# Build the IL2CPP runtime (libil2cpp + Boehm GC + baselib) natively for
# macOS arm64, using Unity's own IL2CPP toolchain from the user's install, so
# the compiler flags match a real Unity 2022.3.62f2 Mac player build exactly.
#
# IL2CPP needs managed input, so we feed it tools/il2cpp-probe/Probe.cs (our
# own tiny assembly) plus Unity's unityaot-macos mscorlib. The output is a
# native arm64 GameAssembly.dylib with the runtime inside, and the exact
# compile flags, both written to <work>/libil2cpp/.
#
#   tools/build_libil2cpp.sh [--clean]
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }

[[ -f "$REPO/.work.conf" ]] || die "run ./setup.sh first"
source "$REPO/.work.conf"
WORK="${SYBERIA_WORK:?}"
[[ -f "$WORK/unity.env" ]] || die "run tools/find_unity.sh first"
source "$WORK/unity.env"

OUT="$WORK/libil2cpp"
[[ "${1:-}" == "--clean" ]] && rm -rf "$OUT"
mkdir -p "$OUT/asm"

DOTNET="$UNITY_APP/Contents/NetCoreRuntime/dotnet"
CSC="$UNITY_APP/Contents/DotNetSdkRoslyn/csc.dll"
AOT="$UNITY_APP/Contents/MonoBleedingEdge/lib/mono/unityaot-macos"
MSS="$UNITY_APP/Contents/PlaybackEngines/MacStandaloneSupport"
for f in "$DOTNET" "$CSC" "$AOT/mscorlib.dll" "$MSS/baselib.a" "$IL2CPP_DIR/build/deploy/il2cpp.dll"; do
  [[ -e "$f" ]] || die "missing from the Unity install: $f"
done

info "compiling the probe assembly"
"$DOTNET" "$CSC" -nologo -nostdlib -noconfig -target:library -optimize \
  -r:"$AOT/mscorlib.dll" -out:"$OUT/asm/Probe.dll" "$REPO/tools/il2cpp-probe/Probe.cs"
cp "$AOT/mscorlib.dll" "$OUT/asm/"

# Match the game's own IL2CPP build settings:
# - Unity's Editor turns on null checks and array-bounds checks for players.
# - The game's boot.config sets gc-max-time-slice when it was built with the
#   incremental GC; then generated code calls a write barrier on every pointer
#   store, and the runtime must be built with write barriers to match.
GAME_OPTS=(--emit-null-checks --enable-array-bounds-check)
BOOT="$WORK/game/SyberiaHD_Data/boot.config"
SLICE=$(sed -n 's/^gc-max-time-slice=\([0-9][0-9]*\).*/\1/p' "$BOOT" 2>/dev/null | head -1)
if [[ -n "$SLICE" && "$SLICE" != 0 ]]; then
  GAME_OPTS+=(--incremental-g-c-time-slice="$SLICE")
  info "game uses the incremental GC (time slice $SLICE ms): building with write barriers"
fi

info "running Unity IL2CPP for macOS arm64 (first run takes about 30 s)"
if ! "$DOTNET" "$IL2CPP_DIR/build/deploy/il2cpp.dll" \
      --convert-to-cpp --compile-cpp \
      --platform=MacOSX --architecture=ARM64 --configuration=Release \
      --libil2cpp-static --baselib-directory="$MSS" \
      "${GAME_OPTS[@]}" \
      --dotnetprofile=unityaot-macos \
      --directory="$OUT/asm" \
      --generatedcppdir="$OUT/gen" \
      --cachedirectory="$OUT/cache" \
      --data-folder="$OUT/data" \
      --outputpath="$OUT/GameAssembly.dylib" \
      --verbose > "$OUT/build.log" 2>&1; then
  grep -E "error|Error" "$OUT/build.log" | head -20 >&2
  die "IL2CPP build failed; full log: $OUT/build.log"
fi

file "$OUT/GameAssembly.dylib" | grep -q "arm64" || die "output is not an arm64 library"

info "recording the compiler flags Unity used for libil2cpp"
python3 -I - "$OUT/cache/buildstate/bee.dag.json" "$OUT/libil2cpp-flags.txt" <<'EOF'
import json, shlex, sys
dag = json.load(open(sys.argv[1]))
for n in dag.get("Nodes", []):
    act = n.get("Action", "")
    if "clang" in act and "libil2cpp" in json.dumps(n.get("Inputs", [])) and " -c " in act:
        toks = shlex.split(act)
        keep, skip = [], False
        for i, t in enumerate(toks[1:], 1):
            if skip: skip = False; continue
            if t in ("-o", "-x", "-MF", "-MT"): skip = True; continue
            if t.endswith((".cpp", ".c", ".o", ".d")): continue
            keep.append(t)
        open(sys.argv[2], "w").write("\n".join(keep) + "\n")
        break
else:
    sys.exit("no libil2cpp compile step found in the build graph")
EOF

size=$(du -h "$OUT/GameAssembly.dylib" | cut -f1)
nsym=$(nm -gU "$OUT/GameAssembly.dylib" | grep -c ' _il2cpp_' || true)
info "built: $OUT/GameAssembly.dylib ($size, arm64, $nsym il2cpp_* API exports)"
info "flags: $OUT/libil2cpp-flags.txt"
