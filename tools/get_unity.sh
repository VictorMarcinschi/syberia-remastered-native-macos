#!/usr/bin/env bash
# Download Unity 2022.3.62f2 (the Apple Silicon editor) and its Mac Build
# Support (IL2CPP) module from Unity's servers, check that both packages carry
# Unity's Developer ID signature, and expand them into
# ~/Applications/Unity/Hub/Editor/2022.3.62f2, where Unity Hub keeps editors
# and tools/find_unity.sh looks. No administrator rights are needed, and
# nothing is run from the packages. About 5 GB to download, 9 GB installed.
# Running it means accepting Unity's terms (https://unity.com/legal).
#
#   tools/get_unity.sh [--downloads DIR] [--dest DIR]
#
# For the installer app: "@@progress <bytes> <total>" lines while downloading.
set -euo pipefail
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
info() { printf '==> %s\n' "$*"; }

VERSION=2022.3.62f2 CHANGESET=7670c08855a9
BASE="https://download.unity3d.com/download_unity/$CHANGESET"
EDITOR_PKG="Unity-$VERSION.pkg"
MODULE_PKG="UnitySetup-Mac-IL2CPP-Support-for-Editor-$VERSION.pkg"
DL="$HOME/Library/Application Support/SyberiaNative-install/downloads"
DEST="$HOME/Applications/Unity/Hub/Editor/$VERSION"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --downloads) DL="${2:?}"; shift 2 ;;
    --dest) DEST="${2:?}"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
[[ -e "$DEST/Unity.app" ]] && die "$DEST/Unity.app already exists"
mkdir -p "$DL"

CHILD=""
on_term() { [[ -n "$CHILD" ]] && kill "$CHILD" 2>/dev/null; echo "cancelled" >&2; exit 143; }
trap on_term TERM INT HUP

size_of() { curl -fsSIL "$1" | tr -d '\r' | awk 'tolower($1)=="content-length:"{n=$2} END{print n+0}'; }
EDITOR_URL="$BASE/MacEditorInstallerArm64/$EDITOR_PKG"
MODULE_URL="$BASE/MacEditorTargetInstaller/$MODULE_PKG"
S1="$(size_of "$EDITOR_URL")" S2="$(size_of "$MODULE_URL")"
[[ "$S1" -gt 0 && "$S2" -gt 0 ]] || die "can't reach Unity's download server (download.unity3d.com)"
TOTAL=$((S1 + S2))
free=$(df -k "$DL" | awk 'NR==2{print $4}')
[[ $((free * 1024)) -gt $((TOTAL * 3)) ]] || die "not enough free space for Unity (about $((TOTAL * 3 / 1000000000)) GB needed)"

have() { local f="$DL/$1"; [[ -f "$f" ]] && stat -f %z "$f" || echo 0; }
info "downloading Unity $VERSION and Mac Build Support (IL2CPP), $((TOTAL / 1000000)) MB"
for pair in "$EDITOR_PKG $EDITOR_URL $S1" "$MODULE_PKG $MODULE_URL $S2"; do
  read -r name url size <<< "$pair"
  [[ "$(have "$name")" == "$size" ]] && continue
  curl -fL --retry 5 -sS -C - -o "$DL/$name" "$url" & CHILD=$!
  while kill -0 "$CHILD" 2>/dev/null; do
    echo "@@progress $(( $(have "$EDITOR_PKG") + $(have "$MODULE_PKG") )) $TOTAL"
    sleep 1
  done
  wait "$CHILD" || die "download failed: $url"
  CHILD=""
  [[ "$(have "$name")" == "$size" ]] || die "$name is incomplete; run this again to resume"
done
echo "@@progress $TOTAL $TOTAL"

for p in "$EDITOR_PKG" "$MODULE_PKG"; do
  sig="$(pkgutil --check-signature "$DL/$p" 2>&1 || true)"
  grep -q "signed by a developer certificate issued by Apple" <<< "$sig" \
    && grep -q "Developer ID Installer: Unity Technologies" <<< "$sig" \
    || { rm -f "$DL/$p"; die "$p is not signed by Unity Technologies (deleted it)"; }
  info "$p: signed by $(grep -m1 -o 'Unity Technologies[^)]*)' <<< "$sig")"
done

X="$DL/expanded"
rm -rf "$X"
mkdir -p "$X"
info "unpacking the editor (a few minutes)"
pkgutil --expand-full "$DL/$EDITOR_PKG" "$X/editor" & CHILD=$!; wait "$CHILD"
info "unpacking Mac Build Support (IL2CPP)"
pkgutil --expand-full "$DL/$MODULE_PKG" "$X/module" & CHILD=$!; wait "$CHILD"
CHILD=""
APP_SRC="$(ls -d "$X"/editor/*.pkg*/Payload/Unity/Unity.app 2>/dev/null | head -1)"
MOD_SRC="$(ls -d "$X"/module/*.pkg*/Payload 2>/dev/null | head -1)"
[[ -d "$APP_SRC" ]] || die "no Unity.app in $EDITOR_PKG"
[[ -d "$MOD_SRC/Variations" ]] || die "no player variations in $MODULE_PKG"
mkdir -p "$DEST"
mv "$APP_SRC" "$DEST/Unity.app"
# the module's payload is the MacStandaloneSupport folder (its package installs
# it there, beside the editor's own Mac support files)
ditto "$MOD_SRC" "$DEST/Unity.app/Contents/PlaybackEngines/MacStandaloneSupport"
rm -rf "$X" "$DL/$EDITOR_PKG" "$DL/$MODULE_PKG"
info "installed $DEST/Unity.app"
