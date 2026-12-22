#!/usr/bin/env bash
# Put together <Game>.app: Unity's Mac player (from your Unity
# install), the recompiled game library, and the game's data from your copy.
# Data files are symlinked, not copied (the shader files stage 5 converted
# come from <work>/shaders), and nothing is written to this repository.
#
#   tools/make_app.sh [--out DIR] [--standalone]    (after recomp/build_game.sh)
#
# --standalone copies everything into the app (what tools/install.sh does),
# so it runs with the work directory gone. On the same APFS volume the copies
# are clones: they take no extra space until one side changes.
#
# The app goes to DIR (default <work>/app). Its path must have no spaces:
# Unity's Mac player hands videos packed in the data files to AVFoundation as
# unityvfs://<path> URLs without escaping them, so with a space in the path no
# video plays (the intro among them). When the work directory has a space
# (~/Library/Application Support does), the default becomes ~/Applications.
#
# Layout (as Unity's own MacPlayer.xcodeproj builds it):
#   Contents/MacOS/<Game>                    player entry point
#   Contents/Frameworks/UnityPlayer.dylib    engine
#   Contents/Frameworks/GameAssembly.dylib   recompiled game code + native libil2cpp
#   Contents/Frameworks/GameAssembly.dll     -> your GameAssembly.dll (the library maps it)
#   Contents/Frameworks/lib*.dylib           -> plugins you provided (tools/setup_fmod.sh)
#   Contents/Resources/PlayerIcon.icns       the icon in your <Game>.exe (tools/game_icon.py)
#   Contents/Resources/Data/...              -> your <Game>_Data files
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }

[[ -f "$REPO/.work.conf" ]] || die "run ./setup.sh first"
source "$REPO/.work.conf"
WORK="${SYBERIA_WORK:?}"
source "$WORK/unity.env"
GAME="$WORK/game"
DATA="$(ls -d "$GAME"/*_Data 2>/dev/null | head -1)"
[[ -d "$DATA" ]] || die "game not prepared: no *_Data in $GAME"
NAME="$(basename "$DATA" _Data)"
LIB="$WORK/recomp/libgame_recomp.dylib"
[[ -f "$LIB" ]] || die "build the game library first: recomp/build_game.sh"
PLAYER="$MAC_PLAYER_VARIATION/UnityPlayer.app"
[[ -n "${RC_DEVELOPMENT_PLAYER:-}" ]] && PLAYER="${MAC_PLAYER_VARIATION/nondevelopment/development}/UnityPlayer.app"
[[ -d "$PLAYER" ]] || die "Mac IL2CPP player not found: $PLAYER"
SRC="$UNITY_APP/Contents/PlaybackEngines/MacStandaloneSupport/Source/Player/MacPlayer/MacPlayerEntryPoint"

OUT="$WORK/app" OUT_GIVEN="" STANDALONE=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) [[ $# -ge 2 ]] || die "--out needs a folder"; OUT="$2" OUT_GIVEN=1; shift 2;;
    --standalone) STANDALONE=1; shift;;
    *) die "unknown option $1 (usage: tools/make_app.sh [--out DIR] [--standalone])";;
  esac
done
if [[ -z "$OUT_GIVEN" && "$OUT" == *" "* ]]; then
  OUT="$HOME/Applications"
  info "the work directory's path has a space, which stops videos from playing; building in $OUT"
fi
[[ "$OUT" == *" "* ]] && warn "$OUT has a space in its path: the game's videos will not play (choose --out without spaces)"
mkdir -p "$OUT"
APP="$OUT/$NAME.app"
C="$APP/Contents"
MARK="$C/Resources/syberia-native"   # marks an app this script built, which it may replace
[[ ! -e "$APP" || -f "$MARK" ]] || die "$APP exists and was not built by this script; move it away or choose --out"
info "assembling $APP"
rm -rf "$APP"
mkdir -p "$C/MacOS" "$C/Frameworks" "$C/Resources/Data/Resources"
echo "$WORK" > "$MARK"
put() {   # put <source> <path in the app>: a link to it, or with --standalone a copy
  if [[ -n "$STANDALONE" ]]; then
    cp -cR "$1" "$2" 2>/dev/null || { rm -rf "$2"; cp -R "$1" "$2"; }
  else
    ln -s "$1" "$2"
  fi
}

cp "$PLAYER/Contents/MacOS/UnityPlayer" "$C/MacOS/$NAME"
cp "$PLAYER/Contents/Frameworks/UnityPlayer.dylib" "$C/Frameworks/"
# a hard link when possible: the library is about 250 MB (a clone when standalone:
# signing it below must not change the work directory's copy)
if [[ -n "$STANDALONE" ]]; then put "$LIB" "$C/Frameworks/GameAssembly.dylib"
else ln -f "$LIB" "$C/Frameworks/GameAssembly.dylib" 2>/dev/null || cp "$LIB" "$C/Frameworks/GameAssembly.dylib"; fi
if [[ -n "$STANDALONE" ]]; then
  # a real file in Frameworks would count as unsigned code when the app is
  # signed: the DLL goes to Resources, with a link where the library looks
  put "$GAME/GameAssembly.dll" "$C/Resources/GameAssembly.dll"
  ln -s ../Resources/GameAssembly.dll "$C/Frameworks/GameAssembly.dll"
else
  ln -s "$GAME/GameAssembly.dll" "$C/Frameworks/GameAssembly.dll"
fi
cp -R "$SRC/Resources/MainMenu.nib" "$C/Resources/"
# the game's own icon, from your copy's executable (Unity's PlayerIcon.icns is
# an empty placeholder; Info.plist names the file)
python3 -I "$REPO/tools/game_icon.py" "$GAME/$NAME.exe" "$C/Resources/PlayerIcon.icns" \
  || { warn "could not read the icon in $NAME.exe; the app gets the generic one"
       cp "$SRC/Resources/PlayerIcon.icns" "$C/Resources/PlayerIcon.icns"; }

# data: everything but the Windows plugins and the Windows built-in resources.
# Files whose shaders stage 5 converted to Metal (tools/shaders/convert.sh)
# come from <work>/shaders instead of your copy.
SHADERS="$WORK/shaders/$(basename "$DATA")"
[[ -d "$SHADERS" ]] || printf '\033[33mwarning:\033[0m no Metal shaders yet (run tools/shaders/convert.sh): the game will not render\n' >&2
pick() {   # the converted file if there is one, else the original
  if [[ -f "$SHADERS/$1" ]]; then echo "$SHADERS/$1"; else echo "$DATA/$1"; fi
}
for f in "$DATA"/*; do
  b="$(basename "$f")"
  case "$b" in
    Plugins|Resources) ;;
    *) put "$(pick "$b")" "$C/Resources/Data/$b" ;;
  esac
done
for f in "$DATA"/Resources/*; do
  b="$(basename "$f")"
  [[ "$b" == "unity default resources" ]] && continue
  put "$(pick "Resources/$b")" "$C/Resources/Data/Resources/$b"
done
# the engine's own built-in resources, with Metal shaders, from the Mac player
# (where its UnityPlayer.app keeps them)
cp "$PLAYER/Contents/Resources/unity default resources" "$C/Resources/"

ID="local.syberia-native.$(echo "$NAME" | tr -cd 'A-Za-z0-9')"
sed -e "s/UnityPlayerExec/$NAME/" \
    -e "s/UNITY_BUNDLE_IDENTIFIER/$ID/" \
    -e "s/UNITY_PLAYER_BUNDLE_NAME/$NAME/" \
    -e "s/UNITY_APPLICATION_CATEGORY/public.app-category.games/" \
    -e "s/UNITY_PLAYER_BUNDLE_VERSION/1.0/" \
    -e "s/UNITY_PLAYER_BUILD_NUMBER/1/" \
    -e "s/DEVELOPMENT_VERSION_WITH_BUILD_NUMBER/$UNITY_VERSION/" \
    -e "s/DEVELOPMENT_COPYRIGHT//" \
    -e "s/DEVELOPMENT_BUILD_NUMBER/$UNITY_VERSION/" \
    "$SRC/Info.plist" > "$C/Info.plist"
plutil -lint "$C/Info.plist" > /dev/null

# ad hoc signatures, binaries first (Apple Silicon runs only signed code)
# plugins with a Mac build that you provided (tools/setup_fmod.sh): the game
# library finds lib<module>.dylib beside itself (runtime/rc_pinvoke.c)
for lib in "$WORK"/plugins/*.dylib; do
  [[ -f "$lib" ]] && put "$lib" "$C/Frameworks/$(basename "$lib")"
done
[[ -f "$WORK/plugins/libfmodstudio.dylib" ]] || warn "no FMOD for Mac in $WORK/plugins (tools/setup_fmod.sh): no audio, and the intro stops"
# (signing the executable seals the bundle: with --standalone that hashes the
# data copied in, about a minute)
info "signing"
codesign -f -s - "$C/Frameworks/UnityPlayer.dylib" "$C/Frameworks/GameAssembly.dylib" 2>&1 | grep -v "replacing existing signature" || true
codesign -f -s - "$C/MacOS/$NAME" 2>&1 | grep -v "replacing existing signature" || true
codesign --verify "$APP" || die "the app's signature does not verify"
touch "$APP"   # so Finder and the Dock read the icon again
# where the app is, for the other scripts and you
echo "$APP" > "$WORK/app.path"
info "built $APP"
echo "run:  open \"$APP\"   (native fullscreen; with the log: \"$C/MacOS/$NAME\" -logFile -)"
