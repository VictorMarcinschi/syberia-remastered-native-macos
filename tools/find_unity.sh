#!/usr/bin/env bash
# Locate the user's own Unity 2022.3.62f2 install and check that it has what
# the port needs: the libil2cpp runtime source and the macOS IL2CPP player.
# Writes the paths to <work>/unity.env (outside the repo).
#
#   tools/find_unity.sh [--unity /path/to/Unity.app]
#
# Install Unity yourself (Unity Hub, your own Unity account and terms):
#   unityhub://2022.3.62f2/7670c08855a9
#   with the "Mac Build Support (IL2CPP)" module.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WANT_VERSION="2022.3.62f2"
WANT_CHANGESET="7670c08855a9"
UNITY_APP="${UNITY_EDITOR:-}"

die()  { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m==>\033[0m %s\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --unity) UNITY_APP="${2:?--unity needs a path to Unity.app}"; shift 2 ;;
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[[ -f "$REPO/.work.conf" ]] || die "run ./setup.sh first"
# shellcheck disable=SC1091
source "$REPO/.work.conf"
WORK="${SYBERIA_WORK:?}"

hint() {
  cat >&2 <<EOF

Unity $WANT_VERSION was not found. Install it with Unity Hub:
  1. brew install --cask unity-hub   (or download Unity Hub from unity.com)
  2. open "unityhub://$WANT_VERSION/$WANT_CHANGESET"
  3. tick "Mac Build Support (IL2CPP)", then install
Then run this script again, or pass --unity /path/to/Unity.app
EOF
  exit 1
}

# --- find Unity.app ----------------------------------------------------------
if [[ -z "$UNITY_APP" ]]; then
  for c in \
    "/Applications/Unity/Hub/Editor/$WANT_VERSION/Unity.app" \
    "$HOME/Applications/Unity/Hub/Editor/$WANT_VERSION/Unity.app" \
    "/Applications/Unity $WANT_VERSION/Unity.app" \
    "/Applications/Unity/Unity.app"; do
    [[ -d "$c" ]] && { UNITY_APP="$c"; break; }
  done
fi
if [[ -z "$UNITY_APP" ]]; then
  # Hub lets users pick a custom install folder; ask Spotlight.
  UNITY_APP="$(mdfind "kMDItemCFBundleIdentifier == 'com.unity3d.UnityEditor5.x'" 2>/dev/null \
    | while read -r app; do
        v=$(defaults read "$app/Contents/Info" CFBundleVersion 2>/dev/null || true)
        [[ "$v" == "$WANT_VERSION" ]] && { echo "$app"; break; }
      done || true)"
fi
[[ -n "$UNITY_APP" && -d "$UNITY_APP" ]] || hint
UNITY_APP="$(cd "$UNITY_APP" && pwd)"
info "Unity: $UNITY_APP"

# --- version -------------------------------------------------------------------
v=$(defaults read "$UNITY_APP/Contents/Info" CFBundleVersion 2>/dev/null || echo "?")
[[ "$v" == "$WANT_VERSION" ]] || die "this is Unity $v; the game was built with $WANT_VERSION (they must match exactly)"
ok "version $v"
arch=$(lipo -archs "$UNITY_APP/Contents/MacOS/Unity" 2>/dev/null || echo "?")
ok "editor architectures: $arch"

# --- libil2cpp source ------------------------------------------------------
IL2CPP_DIR="$UNITY_APP/Contents/il2cpp"
LIBIL2CPP="$IL2CPP_DIR/libil2cpp"
[[ -f "$LIBIL2CPP/il2cpp-api.h" ]] || die "libil2cpp source not found at $LIBIL2CPP"
n_src=$(find "$LIBIL2CPP" -name '*.cpp' | wc -l | tr -d ' ')
ok "libil2cpp source ($n_src .cpp files)"
[[ -d "$IL2CPP_DIR/external" ]] && ok "il2cpp external libraries (bdwgc, brotli, …)"

# Metadata version the runtime expects must match the game's (v31).
meta_ver=$(grep -rhoE 'kIl2CppMetadataVersion|IL2CPP_METADATA_VERSION' "$LIBIL2CPP/vm" "$LIBIL2CPP" 2>/dev/null | head -1 || true)
[[ -n "$meta_ver" ]] && ok "metadata version symbol present ($meta_ver)"

# --- macOS IL2CPP player ---------------------------------------------------
# The IL2CPP module installs a player variation under PlaybackEngines, either
# inside Unity.app or next to it, depending on the Unity version and installer.
PLAYER_VARIATION=""
for pe in "$UNITY_APP/Contents/PlaybackEngines/MacStandaloneSupport" \
          "$(dirname "$UNITY_APP")/PlaybackEngines/MacStandaloneSupport"; do
  [[ -d "$pe/Variations" ]] || continue
  for var in "$pe"/Variations/*il2cpp*; do
    [[ -d "$var" ]] || continue
    case "$(basename "$var")" in
      *development*nondevelopment*|*nondevelopment*) ;;  # release player
      *) continue ;;
    esac
    # Prefer a variation that contains arm64 code.
    # The engine lives in UnityPlayer.app/Contents/Frameworks/UnityPlayer.dylib;
    # never pick the debug-symbol copy inside UnityPlayer.dSYM.
    bin="$var/UnityPlayer.app/Contents/Frameworks/UnityPlayer.dylib"
    [[ -f "$bin" ]] || bin=$(find "$var" -type f -name 'UnityPlayer.dylib' -not -path '*.dSYM/*' 2>/dev/null | head -1)
    [[ -n "$bin" ]] || continue
    if lipo -archs "$bin" 2>/dev/null | grep -q arm64; then
      PLAYER_VARIATION="$var"; PLAYER_BIN="$bin"; break 2
    fi
  done
done
if [[ -z "$PLAYER_VARIATION" ]]; then
  echo >&2
  echo "Variations found:" >&2
  ls -1d "$UNITY_APP"/Contents/PlaybackEngines/MacStandaloneSupport/Variations/* \
         "$(dirname "$UNITY_APP")"/PlaybackEngines/MacStandaloneSupport/Variations/* 2>/dev/null >&2 || echo "  (none)" >&2
  die "no arm64 macOS IL2CPP release player found: add the \"Mac Build Support (IL2CPP)\" module in Unity Hub"
fi
ok "macOS IL2CPP player: $(basename "$PLAYER_VARIATION") ($(lipo -archs "$PLAYER_BIN"))"

# --- record ----------------------------------------------------------------
cat > "$WORK/unity.env" <<EOF
UNITY_APP=$(printf %q "$UNITY_APP")
UNITY_VERSION=$WANT_VERSION
IL2CPP_DIR=$(printf %q "$IL2CPP_DIR")
LIBIL2CPP=$(printf %q "$LIBIL2CPP")
MAC_PLAYER_VARIATION=$(printf %q "$PLAYER_VARIATION")
MAC_PLAYER_BIN=$(printf %q "$PLAYER_BIN")
EOF
info "saved: $WORK/unity.env"
