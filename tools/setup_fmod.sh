#!/usr/bin/env bash
# Takes your copy of the FMOD Engine for macOS (the .dmg from fmod.com, or the
# folder it holds) and puts its two libraries in <work>/plugins, where
# tools/make_app.sh links them into the app. The game ships FMOD Studio as a
# Windows DLL; its P/Invokes go to these instead (recomp/pinvokes.py,
# runtime/rc_pinvoke.c). FMOD is not part of this repository: download it
# yourself (sign in at fmod.com, Download, FMOD Engine, version 2.02.21, Mac).
#   tools/setup_fmod.sh <fmodstudioapi20221mac-installer.dmg | folder>
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }
die() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
[[ $# -eq 1 ]] || die "usage: tools/setup_fmod.sh <FMOD Engine .dmg or folder>"
[[ -f "$REPO/.work.conf" ]] || die "run ./setup.sh first"
source "$REPO/.work.conf"; WORK="$SYBERIA_WORK"
WANT=0x00020221   # the version the game's fmodstudio.dll is (2.02.21)

SRC="$1" MNT=""
MOUNTED="$WORK/fmod.mount"   # where the image is mounted, for a run that was killed
cleanup() { [[ -n "$MNT" ]] && hdiutil detach -quiet "$MNT" && rm -f "$MOUNTED" || true; }
trap cleanup EXIT
if [[ -f "$MOUNTED" ]]; then hdiutil detach -quiet "$(cat "$MOUNTED")" 2>/dev/null || true; rm -f "$MOUNTED"; fi
if [[ -f "$SRC" && "$SRC" == *.dmg ]]; then
  MNT="$(mktemp -d)"
  echo "$MNT" > "$MOUNTED"
  info "mounting $(basename "$SRC") (read only)"
  hdiutil attach -quiet -readonly -nobrowse -mountpoint "$MNT" "$SRC" || die "could not mount $SRC"
  SRC="$MNT"
fi
[[ -d "$SRC" ]] || die "$SRC is neither a .dmg nor a folder"

find_one() { find "$SRC" -path "*$1" -not -path "*/examples/*" 2>/dev/null | head -1; }
CORE="$(find_one "api/core/lib/libfmod.dylib")"
STUDIO="$(find_one "api/studio/lib/libfmodstudio.dylib")"
HDR="$(find_one "api/core/inc/fmod_common.h")"
[[ -n "$CORE" && -n "$STUDIO" ]] || die "no api/core/lib/libfmod.dylib and api/studio/lib/libfmodstudio.dylib in $1 (is it the FMOD Engine for Mac?)"

if [[ -n "$HDR" ]]; then
  VER="$(sed -n 's/^#define FMOD_VERSION *\(0x[0-9a-fA-F]*\).*/\1/p' "$HDR" | head -1)"
  info "FMOD version $VER"
  [[ $((VER >> 8)) == $((WANT >> 8)) ]] || die "the game was built with FMOD 2.02.x ($WANT); this is $VER"
  [[ $((VER)) == $((WANT)) ]] || echo "warning: the game was built with $WANT; $VER may still work (same 2.02 API)"
else
  echo "warning: fmod_common.h not found, version not checked"
fi
for f in "$CORE" "$STUDIO"; do
  lipo -archs "$f" | grep -qw arm64 || die "$(basename "$f") has no arm64 code"
done

DST="$WORK/plugins"
mkdir -p "$DST"
info "copying the arm64 libraries to $DST"
for f in "$CORE" "$STUDIO"; do
  out="$DST/$(basename "$f")"
  rm -f "$out"
  lipo "$f" -thin arm64 -output "$out" 2>/dev/null || cp "$f" "$out"
  chmod u+w "$out"
done
# libfmodstudio loads @rpath/libfmod.dylib: let it find it beside itself
if otool -L "$DST/libfmodstudio.dylib" | grep -q "@rpath/libfmod.dylib" \
   && ! otool -l "$DST/libfmodstudio.dylib" | grep -A2 LC_RPATH | grep -q "@loader_path$"; then
  install_name_tool -add_rpath @loader_path "$DST/libfmodstudio.dylib"
fi
codesign -f -s - "$DST/libfmod.dylib" "$DST/libfmodstudio.dylib" 2>/dev/null
info "done; run tools/make_app.sh to put them in the app"
